"""Device scopes — the deck routes a scoped brain-link device may call.

A brain-link device (``navig.store.os_devices``, kind ``brain``) counts as the operator:
its token opens every deck route. That is right for the owner's second computer and far
too wide for a single-purpose client such as a headset app, where a stolen token should
reach what the app uses and nothing else.

A scope is a NAME on the device record. The routes behind the name live here, in code,
so tightening or extending a scope is a release, not a data migration, and a device can
never carry a route list of its own. The owner picks the name when making the link
(``navig os link --scope presence``); it rides on the pairing code and is copied to the
device at redeem time.

Rules, enforced by :func:`scope_allows` and ``deck_auth_middleware``:

* no scope (``""``) — the whole deck, exactly as before scopes existed;
* a known scope — only its (method, path) pairs, matched against the whole path;
* an unknown scope — nothing. A device whose scope this build does not know is denied,
  never widened: a name can outlive the code that defined it.

Paths are matched with ``fullmatch`` against ``request.path`` (already decoded and, for
relayed calls, already rewritten by ``navig.cloud.uplink``, which refuses dot segments
and encoded separators before the request reaches the deck). The query string is not
part of the match.
"""

from __future__ import annotations

import re

_ID = r"[A-Za-z0-9_-]{1,64}"

# NAVIG Presence (apps/presence): every (method, path) HostClient calls in
# Packages/run.navig.presence.core/Runtime/Link.cs. tests/gateway/test_device_scopes.py
# reads that file and fails when a call there is missing here, so the two cannot drift.
_PRESENCE: tuple[tuple[str, str], ...] = (
    ("GET", r"/api/deck/status"),
    ("POST", r"/api/deck/ask"),
    ("POST", r"/api/deck/voice/transcribe"),
    ("POST", r"/api/deck/voice/speak"),
    ("GET", r"/api/deck/mind"),
    ("GET", r"/api/deck/monitor"),
    ("GET", r"/api/deck/board"),
    ("GET", r"/api/deck/planner/today"),
    ("GET", r"/api/deck/memory/facts"),
    ("POST", r"/api/deck/brain/data/runtime/list_missions"),
    ("POST", r"/api/deck/inbox/capture"),
    ("POST", r"/api/deck/planner/tasks"),
    ("POST", rf"/api/deck/planner/tasks/{_ID}/(?:done|reopen)"),
    ("POST", rf"/api/deck/board/cards/{_ID}/move"),
    ("POST", rf"/api/deck/board/goals/{_ID}/run"),
    ("GET", r"/api/deck/customize/instructions/(?:USER|SOUL)\.md"),
)


def _compile(pairs: tuple[tuple[str, str], ...]) -> tuple[tuple[str, re.Pattern[str]], ...]:
    return tuple((method, re.compile(pattern)) for method, pattern in pairs)


SCOPES: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "presence": _compile(_PRESENCE),
}

SCOPE_SUMMARIES: dict[str, str] = {
    "presence": "NAVIG Presence headset: ask, voice, and its own view of goals, tasks, facts and missions",
}


def known_scope(name: str) -> bool:
    """True for no scope and for a scope this build defines."""
    return not name or name in SCOPES


def scope_allows(name: str, method: str, path: str) -> bool:
    """May a device with scope *name* make this request?"""
    if not name:
        return True
    rules = SCOPES.get(name)
    if rules is None:
        return False
    return any(method == allowed and pattern.fullmatch(path) for allowed, pattern in rules)
