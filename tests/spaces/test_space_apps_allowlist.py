"""Per-space pinned apps (`app_allowlist`) — the desktop sidebar view-filter.

Covers the P3 slice of the deck→desktop apps migration (locked 2026-07-09):
- `SpaceManifest.app_allowlist` (empty/absent = all; order preserved)
- `_space_card()` emitting `app_allowlist` + `counts.apps` on /spaces/scan
- `POST /api/deck/spaces/{id}/apps` writing the manifest (unknown keys kept,
  bare `.navig/` bootstrapped, YAML refused, bad bodies rejected)

The allow-list is a VIEW-FILTER over globally-enabled modules — these tests
also pin that it never touches module enablement.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest

pytest.importorskip("aiohttp")

import navig.gateway.deck.routes.catalog as cat
from navig.spaces.space_manifest import load_space_manifest


@dataclass
class _Cfg:
    path: str
    scope: str = "global"


class _Req:
    """Stand-in for aiohttp.web.Request (match_info + json body)."""

    def __init__(self, sid: str, body: object = None):
        self.match_info = {"id": sid}
        self._body = body

    async def json(self):
        return self._body


def _mk_space(tmp_path: Path, manifest: dict | None) -> Path:
    space = tmp_path / "demo-space"
    (space / ".navig").mkdir(parents=True)
    if manifest is not None:
        (space / ".navig" / "space.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
    return space


def _patch_discovery(monkeypatch, space: Path, sid: str = "demo-space") -> None:
    monkeypatch.setattr(
        "navig.spaces.resolver.discover_space_paths",
        lambda include_disabled=True: {sid: _Cfg(path=str(space))},
    )


# ── manifest property ─────────────────────────────────────────────────────────

def test_app_allowlist_absent_means_all(tmp_path):
    space = _mk_space(tmp_path, {"id": "demo-space"})
    assert load_space_manifest(space).app_allowlist == []


def test_app_allowlist_preserves_order_and_normalizes(tmp_path):
    space = _mk_space(
        tmp_path,
        {"id": "demo-space", "apps": ["finance", " deploys ", {"id": "database"}, 7]},
    )
    # order kept; strings stripped; dict entries resolve by id; junk dropped
    assert load_space_manifest(space).app_allowlist == ["finance", "deploys", "database"]


# ── /spaces/scan card ─────────────────────────────────────────────────────────

def test_space_card_carries_allowlist_and_count(tmp_path):
    space = _mk_space(tmp_path, {"id": "demo-space", "apps": ["life", "health"]})
    card = cat._space_card("demo-space", _Cfg(path=str(space)), active_path=None)
    assert card["app_allowlist"] == ["life", "health"]
    assert card["counts"]["apps"] == 2


def test_space_card_empty_allowlist_for_bare_space(tmp_path):
    space = _mk_space(tmp_path, None)  # bare .navig/, no manifest
    card = cat._space_card("demo-space", _Cfg(path=str(space)), active_path=None)
    assert card["app_allowlist"] == []
    assert card["counts"]["apps"] == 0


# ── POST /api/deck/spaces/{id}/apps ───────────────────────────────────────────

async def test_write_pins_and_preserves_unknown_keys(tmp_path, monkeypatch):
    space = _mk_space(
        tmp_path, {"id": "demo-space", "theme": {"accent": "teal"}, "skills": ["ssh"]}
    )
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_apps(_Req("demo-space", {"apps": ["finance", "deploys"]}))
    assert resp.status == 200

    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert data["apps"] == ["finance", "deploys"]
    assert data["theme"] == {"accent": "teal"}      # unknown keys survive
    assert data["skills"] == ["ssh"]                 # sibling allow-lists untouched
    assert load_space_manifest(space).app_allowlist == ["finance", "deploys"]


async def test_write_empty_list_means_show_all(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space", "apps": ["finance"]})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_apps(_Req("demo-space", {"apps": []}))
    assert resp.status == 200
    assert load_space_manifest(space).app_allowlist == []


async def test_write_bootstraps_bare_space(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, None)  # no manifest at all
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_apps(_Req("demo-space", {"apps": ["system"]}))
    assert resp.status == 200
    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert data["id"] == "demo-space"
    assert data["apps"] == ["system"]


async def test_write_rejects_bad_bodies(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space"})
    _patch_discovery(monkeypatch, space)

    for body in ({}, {"apps": "finance"}, {"apps": [1, 2]}, {"apps": [""]}):
        resp = await cat.handle_deck_space_apps(_Req("demo-space", body))
        assert resp.status == 400, f"body {body!r} should be rejected"


async def test_write_unknown_space_404(tmp_path, monkeypatch):
    _patch_discovery(monkeypatch, _mk_space(tmp_path, None))
    resp = await cat.handle_deck_space_apps(_Req("other-space", {"apps": ["x"]}))
    assert resp.status == 404


async def test_write_refuses_yaml_manifest(tmp_path, monkeypatch):
    space = tmp_path / "yaml-space"
    (space / ".navig").mkdir(parents=True)
    (space / ".navig" / "space.yaml").write_text("id: yaml-space\n", encoding="utf-8")
    _patch_discovery(monkeypatch, space, sid="yaml-space")

    resp = await cat.handle_deck_space_apps(_Req("yaml-space", {"apps": ["x"]}))
    assert resp.status == 409


# ── POST /api/deck/spaces/{id}/books (sibling of /apps, same safe writer) ──────

async def test_books_write_sets_and_preserves_keys(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space", "theme": {"accent": "teal"}, "apps": ["finance"]})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_books(_Req("demo-space", {"books": " Company "}))
    assert resp.status == 200
    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert data["books"] == "Company"          # trimmed
    assert data["theme"] == {"accent": "teal"}  # unknown keys survive
    assert data["apps"] == ["finance"]          # sibling allow-list untouched
    assert load_space_manifest(space).books == "Company"


async def test_books_write_null_clears(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space", "books": "Company", "keep": 1})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_books(_Req("demo-space", {"books": None}))
    assert resp.status == 200
    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert "books" not in data          # cleared, not written as null
    assert data["keep"] == 1
    assert load_space_manifest(space).books is None


async def test_books_write_empty_string_clears(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space", "books": "Company"})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_books(_Req("demo-space", {"books": "   "}))
    assert resp.status == 200
    assert load_space_manifest(space).books is None


async def test_books_write_bootstraps_bare_space(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, None)  # bare .navig/
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_books(_Req("demo-space", {"books": "Personal"}))
    assert resp.status == 200
    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert data["id"] == "demo-space" and data["books"] == "Personal"


async def test_books_write_rejects_bad_bodies(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space"})
    _patch_discovery(monkeypatch, space)

    for body in ({}, {"books": 7}, {"books": ["x"]}, {"books": {"a": 1}}):
        resp = await cat.handle_deck_space_books(_Req("demo-space", body))
        assert resp.status == 400, f"body {body!r} should be rejected"


async def test_books_write_unknown_space_404(tmp_path, monkeypatch):
    _patch_discovery(monkeypatch, _mk_space(tmp_path, None))
    resp = await cat.handle_deck_space_books(_Req("other-space", {"books": "X"}))
    assert resp.status == 404


async def test_books_write_refuses_yaml_manifest(tmp_path, monkeypatch):
    space = tmp_path / "yaml-space"
    (space / ".navig").mkdir(parents=True)
    (space / ".navig" / "space.yaml").write_text("id: yaml-space\n", encoding="utf-8")
    _patch_discovery(monkeypatch, space, sid="yaml-space")

    resp = await cat.handle_deck_space_books(_Req("yaml-space", {"books": "X"}))
    assert resp.status == 409


# ── POST /api/deck/spaces/{id}/info (the desktop's "Edit details" dialog) ──────

async def test_info_write_sets_name_and_description_preserving_keys(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space", "name": "demo", "apps": ["finance"]})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_info(
        _Req("demo-space", {"display_name": "  Company Business ", "description": "Invoices and clients"})
    )
    assert resp.status == 200
    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert data["display_name"] == "Company Business"    # trimmed
    assert data["description"] == "Invoices and clients"
    assert data["id"] == "demo-space" and data["name"] == "demo"  # identity untouched
    assert data["apps"] == ["finance"]
    m = load_space_manifest(space)
    assert m.resolved_name == "Company Business" and m.resolved_id == "demo-space"


async def test_info_write_only_touches_the_keys_sent(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space", "display_name": "Old", "description": "Keep me"})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_info(_Req("demo-space", {"display_name": "New"}))
    assert resp.status == 200
    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert data["display_name"] == "New" and data["description"] == "Keep me"


async def test_info_write_empty_or_null_clears(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space", "display_name": "X", "description": "Y"})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_info(_Req("demo-space", {"display_name": "  ", "description": None}))
    assert resp.status == 200
    data = json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    assert "display_name" not in data and "description" not in data


async def test_info_write_pins_the_id_before_a_name_could_become_it(tmp_path, monkeypatch):
    # display_name is resolved_id's last fallback: without the pin, this space would
    # start answering to "Company Business" instead of its id.
    space = _mk_space(tmp_path, {"description": "no id key here"})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_info(_Req("demo-space", {"display_name": "Company Business"}))
    assert resp.status == 200
    assert load_space_manifest(space).resolved_id == "demo-space"


async def test_info_write_bootstraps_bare_space(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, None)
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_info(_Req("demo-space", {"description": "Fresh"}))
    assert resp.status == 200
    m = load_space_manifest(space)
    assert m.resolved_id == "demo-space" and m.get("description") == "Fresh"


async def test_info_write_rejects_bad_bodies(tmp_path, monkeypatch):
    _patch_discovery(monkeypatch, _mk_space(tmp_path, {"id": "demo-space"}))
    for body in ({}, [], {"other": 1}, {"display_name": 7}, {"description": ["x"]}, {"display_name": "x" * 81}):
        resp = await cat.handle_deck_space_info(_Req("demo-space", body))
        assert resp.status == 400, body


async def test_info_write_unknown_space_404(tmp_path, monkeypatch):
    _patch_discovery(monkeypatch, _mk_space(tmp_path, None))
    resp = await cat.handle_deck_space_info(_Req("other-space", {"display_name": "X"}))
    assert resp.status == 404


async def test_info_write_refuses_yaml_and_nested_manifests(tmp_path, monkeypatch):
    space = tmp_path / "yaml-space"
    (space / ".navig").mkdir(parents=True)
    (space / ".navig" / "space.yaml").write_text("id: yaml-space\n", encoding="utf-8")
    _patch_discovery(monkeypatch, space, sid="yaml-space")
    resp = await cat.handle_deck_space_info(_Req("yaml-space", {"display_name": "X"}))
    assert resp.status == 409

    # Fields nested under "space:" win on read, so a top-level write would change
    # nothing while reporting success — refuse it instead.
    nested = _mk_space(tmp_path / "n", {"space": {"id": "demo-space", "display_name": "Inner"}})
    _patch_discovery(monkeypatch, nested)
    resp = await cat.handle_deck_space_info(_Req("demo-space", {"display_name": "Outer"}))
    assert resp.status == 409


async def test_info_write_refused_nested_manifest_is_left_byte_identical(tmp_path, monkeypatch):
    # A 409 must not have written first: a shadowed top-level copy would become the
    # effective value after a later schema edit.
    nested = _mk_space(tmp_path, {"space": {"id": "demo-space", "display_name": "Inner"}})
    _patch_discovery(monkeypatch, nested)
    manifest = nested / ".navig" / "space.json"
    before = manifest.read_bytes()
    resp = await cat.handle_deck_space_info(_Req("demo-space", {"display_name": "Outer"}))
    assert resp.status == 409
    assert manifest.read_bytes() == before


async def test_info_write_sets_and_clears_category(tmp_path, monkeypatch):
    space = _mk_space(tmp_path, {"id": "demo-space"})
    _patch_discovery(monkeypatch, space)

    resp = await cat.handle_deck_space_info(_Req("demo-space", {"category": " Admin "}))
    assert resp.status == 200 and json.loads(resp.body)["data"]["category"] == "Admin"
    resp = await cat.handle_deck_space_info(_Req("demo-space", {"category": ""}))
    assert resp.status == 200
    assert "category" not in json.loads((space / ".navig" / "space.json").read_text(encoding="utf-8"))
    resp = await cat.handle_deck_space_info(_Req("demo-space", {"category": "x" * 41}))
    assert resp.status == 400


# ── POST /api/deck/spaces/repath · /forget (the desktop's Change folder… / Delete…) ──


class _BodyReq:
    def __init__(self, body: object):
        self._body = body
        self.match_info = {}

    async def json(self):
        return self._body


@pytest.fixture
def registry_file(tmp_path, monkeypatch):
    import navig.spaces.registry as reg

    path = tmp_path / "spaces.json"
    monkeypatch.setattr(reg, "_registry_file", lambda: path)
    return path


async def test_repath_carries_the_registered_row_and_its_decisions(tmp_path, registry_file):
    import navig.spaces.registry as reg

    old = _mk_space(tmp_path / "old", {"id": "demo-space"})
    reg.register(old, id="demo-space")
    reg.set_enabled("demo-space", False)  # a decision, not a derivation — must survive
    new = _mk_space(tmp_path / "new", {"id": "demo-space"})

    resp = await cat.handle_deck_space_repath(_BodyReq({"old_path": str(old), "new_path": str(new)}))
    assert resp.status == 200 and json.loads(resp.body)["data"]["carried"] is True
    rows = reg.load_registry()["spaces"]
    assert len(rows) == 1 and reg._norm(rows[0]["path"]) == reg._norm(new) and rows[0]["enabled"] is False


async def test_repath_registers_a_discovery_only_space_at_its_new_place(tmp_path, registry_file):
    import navig.spaces.registry as reg

    new = _mk_space(tmp_path / "new", {"id": "demo-space", "display_name": "Demo"})
    resp = await cat.handle_deck_space_repath(_BodyReq({"old_path": str(tmp_path / "gone"), "new_path": str(new)}))
    assert resp.status == 200 and json.loads(resp.body)["data"]["carried"] is False
    (row,) = reg.load_registry()["spaces"]
    assert row["id"] == "demo"  # the canonical id: normalize_space_name drops "-space"


async def test_repath_refuses_a_folder_that_is_not_a_space(tmp_path, registry_file):
    plain = tmp_path / "plain"
    plain.mkdir()
    for body in ({"old_path": "a", "new_path": str(plain)}, {"new_path": str(plain)}, {}):
        resp = await cat.handle_deck_space_repath(_BodyReq(body))
        assert resp.status == 400, body


async def test_forget_drops_the_row_and_leaves_the_folder(tmp_path, registry_file):
    import navig.spaces.registry as reg

    space = _mk_space(tmp_path, {"id": "demo-space"})
    reg.register(space, id="demo-space")
    resp = await cat.handle_deck_space_forget(_BodyReq({"path": str(space)}))
    assert json.loads(resp.body)["data"]["forgotten"] is True
    assert reg.load_registry()["spaces"] == [] and space.is_dir()
    resp = await cat.handle_deck_space_forget(_BodyReq({"path": str(space)}))
    assert resp.status == 200 and json.loads(resp.body)["data"]["forgotten"] is False


# ── a malformed body is the client's error (400), not a logged 500 ─────────────


class _BadJsonReq(_Req):
    async def json(self):
        raise json.JSONDecodeError("Expecting value", "", 0)


@pytest.mark.parametrize(
    "handler",
    [
        cat.handle_deck_space_apps,
        cat.handle_deck_space_app_sections,
        cat.handle_deck_space_books,
        cat.handle_deck_space_info,
    ],
)
async def test_space_writes_reject_malformed_json_with_400(tmp_path, monkeypatch, handler):
    _patch_discovery(monkeypatch, _mk_space(tmp_path, {"id": "demo-space"}))
    resp = await handler(_BadJsonReq("demo-space"))
    assert resp.status == 400
    assert "invalid JSON" in json.loads(resp.body)["error"]
