"""Device scopes: which deck routes a scoped brain-link device may call.

The rules are small and each one is a way a limited token could turn out not to be
limited: a pattern that matches more than it says, a method that is not checked, a name
nobody defined being read as "no limit".
"""

from __future__ import annotations

import pytest

from navig.gateway.deck.scopes import SCOPE_SUMMARIES, SCOPES, known_scope, scope_allows

# One request for every rule in the presence scope, as NAVIG Presence sends it.
PRESENCE_CALLS = [
    ("GET", "/api/deck/status"),
    ("POST", "/api/deck/ask"),
    ("POST", "/api/deck/voice/transcribe"),
    ("POST", "/api/deck/voice/speak"),
    ("GET", "/api/deck/mind"),
    ("GET", "/api/deck/monitor"),
    ("GET", "/api/deck/board"),
    ("GET", "/api/deck/planner/today"),
    ("GET", "/api/deck/memory/facts"),
    ("POST", "/api/deck/brain/data/runtime/list_missions"),
    ("POST", "/api/deck/inbox/capture"),
    ("POST", "/api/deck/planner/tasks"),
    ("POST", "/api/deck/planner/tasks/t_9f2c/done"),
    ("POST", "/api/deck/planner/tasks/t_9f2c/reopen"),
    ("POST", "/api/deck/board/cards/card-12/move"),
    ("POST", "/api/deck/board/goals/G7/run"),
    ("GET", "/api/deck/customize/instructions/USER.md"),
    ("GET", "/api/deck/customize/instructions/SOUL.md"),
]

OUTSIDE = [
    # Managing devices: the reason a headset must not be the operator.
    ("GET", "/api/deck/os/devices"),
    ("DELETE", "/api/deck/os/devices/abc123"),
    ("POST", "/api/deck/os/link"),
    # The right path with the wrong verb.
    ("POST", "/api/deck/status"),
    ("GET", "/api/deck/ask"),
    ("DELETE", "/api/deck/planner/tasks/t_9f2c"),
    ("PUT", "/api/deck/customize/instructions/USER.md"),
    # A longer or shorter path than the rule.
    ("GET", "/api/deck/status/"),
    ("GET", "/api/deck/board/goals"),
    ("POST", "/api/deck/board/goals/G7/run/now"),
    ("POST", "/api/deck/planner/tasks/t_9f2c/delete"),
    ("GET", "/api/deck"),
    ("GET", "/prefix/api/deck/status"),
    # Siblings of an allowed route.
    ("GET", "/api/deck/customize/instructions/IDENTITY.md"),
    ("GET", "/api/deck/customize/instructions/USERxmd"),
    ("POST", "/api/deck/brain/data/runtime/submit_mission"),
    ("POST", "/api/deck/brain/data/goals/start"),
    ("GET", "/api/deck/memory"),
    # An id is one plain segment: no separators, no dots, bounded.
    ("POST", "/api/deck/board/cards/a/b/move"),
    ("POST", "/api/deck/board/cards/../move"),
    ("POST", "/api/deck/board/cards//move"),
    ("POST", "/api/deck/planner/tasks/" + "x" * 65 + "/done"),
    ("POST", "/api/deck/planner/tasks/a%2Fb/done"),
    # Anything powerful.
    ("POST", "/api/deck/shell/run"),
    ("GET", "/api/deck/config"),
    ("GET", "/api/deck/vault"),
]


@pytest.mark.parametrize(("method", "path"), PRESENCE_CALLS)
def test_presence_may_make_each_call_the_app_makes(method: str, path: str) -> None:
    assert scope_allows("presence", method, path)


@pytest.mark.parametrize(("method", "path"), OUTSIDE)
def test_presence_may_make_no_other_call(method: str, path: str) -> None:
    assert not scope_allows("presence", method, path)


def test_every_presence_rule_is_exercised_above() -> None:
    """A rule added to the scope without a request here would be untested reach."""
    unused = [
        (method, pattern.pattern)
        for method, pattern in SCOPES["presence"]
        if not any(m == method and pattern.fullmatch(p) for m, p in PRESENCE_CALLS)
    ]
    assert unused == []


def test_no_scope_is_the_whole_deck() -> None:
    assert scope_allows("", "DELETE", "/api/deck/os/devices/abc123")


@pytest.mark.parametrize("name", ["Presence", "presence ", "admin", "*", "from-a-newer-build"])
def test_a_name_nobody_defined_allows_nothing(name: str) -> None:
    assert not known_scope(name)
    for method, path in PRESENCE_CALLS:
        assert not scope_allows(name, method, path)


def test_known_scope_accepts_none_and_each_defined_name() -> None:
    assert known_scope("")
    assert all(known_scope(name) for name in SCOPES)
    assert set(SCOPE_SUMMARIES) == set(SCOPES)


@pytest.mark.parametrize("name", sorted(SCOPES))
def test_no_rule_can_match_across_a_path_separator(name: str) -> None:
    """A wildcard that crosses ``/`` turns one route into a subtree. Every rule is
    written out; the only variable part is an id, which cannot contain a separator."""
    for method, pattern in SCOPES[name]:
        assert method in {"GET", "POST", "PUT", "PATCH", "DELETE"}
        for loose in (".*", ".+", "[^", r"\S", r"\w+", r"\W"):
            assert loose not in pattern.pattern, (method, pattern.pattern)
        assert pattern.pattern.startswith("/api/deck/"), pattern.pattern
