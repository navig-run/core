"""A per-node credential lets a worker act only on the missions addressed to it.

`gateway.auth.node_tokens` maps node_id -> token. A node token is accepted only by
the runtime mission routes, and it pins the caller's identity: the node_id is the
credential's, never a value the request chooses, and a mission addressed to another
node is invisible to it. The operator token keeps its full authority.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

aiohttp = pytest.importorskip("aiohttp")

from navig.gateway.routes import common, runtime  # noqa: E402


class _Query(dict):
    pass


class _Request(dict):
    def __init__(self, *, token: str, body: dict | None = None, query: dict | None = None):
        super().__init__()
        self.headers = {"Authorization": f"Bearer {token}", "X-Actor": "test"}
        self.remote = "test"
        self.rel_url = SimpleNamespace(query=_Query(query or {}))
        self.match_info: dict[str, str] = {}
        self._body = body

    async def json(self) -> dict:
        return self._body or {}


class _Mission:
    def __init__(self, mission_id: str, node_id: str | None) -> None:
        self.mission_id = mission_id
        self.node_id = node_id
        self.status = "queued"

    def to_dict(self) -> dict:
        return {"mission_id": self.mission_id, "node_id": self.node_id, "status": self.status}


class _Store:
    def __init__(self, missions: dict[str, _Mission]) -> None:
        self.missions = missions
        self.listed: list[dict] = []
        self.claims: list[dict] = []
        self.advanced: list[str] = []
        self.completed: list[dict] = []
        self.flushed = 0

    def list_missions(self, *, node_id=None, status=None, limit=100):
        self.listed.append({"node_id": node_id, "status": status, "limit": limit})
        return list(self.missions.values())

    def get_mission(self, mission_id: str):
        return self.missions.get(mission_id)

    def claim_mission(self, mission_id: str, *, claimant: str, token=None):
        self.claims.append({"mission_id": mission_id, "claimant": claimant, "token": token})
        return self.missions[mission_id]

    def renew_claim(self, mission_id: str, *, token: str):
        self.claims.append({"mission_id": mission_id, "renew": True, "token": token})
        return self.missions[mission_id]

    def advance_mission(self, mission_id: str, action: str):
        self.advanced.append(action)
        return self.missions[mission_id]

    def complete_mission(self, mission_id: str, *, succeeded: bool, result, error, claim_token=None):
        self.completed.append(
            {
                "mission_id": mission_id,
                "succeeded": succeeded,
                "result": result,
                "error": error,
                "claim_token": claim_token,
            }
        )
        return SimpleNamespace(to_dict=lambda: {"receipt_id": "r-1"})

    def flush(self) -> None:
        self.flushed += 1


class _Gateway:
    def __init__(self, node_tokens: dict[str, str] | None = None, operator_token: str = "op-token"):
        self.config = SimpleNamespace(
            auth_token=operator_token, raw_gateway_cfg=None
        )
        self.config_manager = SimpleNamespace(
            global_config={"gateway": {"auth": {"node_tokens": node_tokens or {}}}}
        )

    async def policy_check(self, *_a, **_k):
        return None


@pytest.fixture()
def store(monkeypatch):
    s = _Store(
        {
            "mine": _Mission("mine", "outpost"),
            "theirs": _Mission("theirs", "neuron"),
            "unassigned": _Mission("unassigned", None),
        }
    )
    monkeypatch.setattr("navig.contracts.store.get_runtime_store", lambda: s)
    return s


OUTPOST = {"outpost": "tok-outpost", "neuron": "tok-neuron"}


def test_node_tokens_reads_live_config_and_ignores_malformed():
    gw = _Gateway({"outpost": "tok", "": "x", "neuron": 5, "other": ""})
    assert common.node_tokens(gw) == {"outpost": "tok"}

    gw2 = SimpleNamespace(
        config=SimpleNamespace(auth_token=None, raw_gateway_cfg={"auth": {"node_tokens": {"n1": "t1"}}})
    )
    assert common.node_tokens(gw2) == {"n1": "t1"}


def test_a_node_token_is_rejected_where_node_credentials_are_not_allowed():
    gw = _Gateway(OUTPOST)
    req = _Request(token="tok-outpost")
    resp = common.require_bearer_auth(req, gw)
    assert resp.status == 401
    assert common.node_principal(req) is None


def test_a_node_token_is_accepted_only_on_opted_in_routes_and_names_its_node():
    gw = _Gateway(OUTPOST)
    req = _Request(token="tok-outpost")
    assert common.require_bearer_auth(req, gw, allow_node_credentials=True) is None
    assert common.node_principal(req) == "outpost"


def test_a_node_token_cannot_create_a_mission(store, monkeypatch):
    gw = _Gateway(OUTPOST)

    async def run():
        return await runtime._create_mission(gw)(
            _Request(token="tok-outpost", body={"title": "t"})
        )

    import asyncio

    resp = asyncio.run(run())
    assert resp.status == 401


def test_a_node_lists_only_its_own_queue(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    resp = asyncio.run(runtime._list_missions(gw)(_Request(token="tok-outpost")))
    assert resp.status == 200
    assert store.listed == [{"node_id": "outpost", "status": None, "limit": 100}]


def test_a_node_cannot_list_another_nodes_queue(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    resp = asyncio.run(
        runtime._list_missions(gw)(_Request(token="tok-outpost", query={"node_id": "neuron"}))
    )
    assert resp.status == 403
    assert store.listed == []


def test_a_node_cannot_read_a_mission_addressed_elsewhere(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    req = _Request(token="tok-outpost")
    req.match_info = {"mission_id": "theirs"}
    resp = asyncio.run(runtime._get_mission(gw)(req))
    assert resp.status == 403


def test_a_node_cannot_claim_a_mission_addressed_to_another_node(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    req = _Request(token="tok-outpost", body={"action": "start"})
    req.match_info = {"mission_id": "theirs"}
    resp = asyncio.run(runtime._advance_mission(gw)(req))
    assert resp.status == 403
    assert store.claims == []


def test_a_node_claim_is_recorded_under_its_own_node_never_the_body_claimant(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    req = _Request(
        token="tok-outpost", body={"action": "start", "claimant": "neuron", "claim_token": "ct"}
    )
    req.match_info = {"mission_id": "mine"}
    resp = asyncio.run(runtime._advance_mission(gw)(req))
    assert resp.status == 200
    assert store.claims == [{"mission_id": "mine", "claimant": "outpost", "token": "ct"}]


def test_a_node_cannot_advance_a_claim_past_start_and_renew(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    req = _Request(token="tok-outpost", body={"action": "succeed"})
    req.match_info = {"mission_id": "mine"}
    resp = asyncio.run(runtime._advance_mission(gw)(req))
    assert resp.status == 403
    assert store.advanced == []


def test_a_node_cannot_complete_a_mission_addressed_to_another_node(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    req = _Request(token="tok-outpost", body={"outcome": "success", "output": {}})
    req.match_info = {"mission_id": "theirs"}
    resp = asyncio.run(runtime._complete_mission(gw)(req))
    assert resp.status == 403
    assert store.completed == []


def test_a_node_completes_its_own_mission(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    req = _Request(token="tok-outpost", body={"outcome": "success", "output": {"ok": True}})
    req.match_info = {"mission_id": "mine"}
    resp = asyncio.run(runtime._complete_mission(gw)(req))
    assert resp.status == 201
    assert [c["mission_id"] for c in store.completed] == ["mine"]


def test_the_operator_token_keeps_full_access(store):
    import asyncio

    gw = _Gateway(OUTPOST)
    req = _Request(token="op-token", body={"action": "succeed"})
    req.match_info = {"mission_id": "theirs"}
    resp = asyncio.run(runtime._advance_mission(gw)(req))
    assert resp.status == 200
    assert store.advanced == ["succeed"]


def test_a_wrong_node_token_is_401_even_when_only_node_tokens_are_configured():
    gw = _Gateway(OUTPOST, operator_token="")
    assert common.require_bearer_auth(
        _Request(token="nope"), gw, allow_node_credentials=True
    ).status == 401
