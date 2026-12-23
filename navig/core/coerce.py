"""Canonical, config-safe value coercion.

**Why this exists.** `navig config set <k> <v>` stores the CLI argument *verbatim* as a
string (a documented sharp edge), so ``navig config set x false`` writes the string
``"false"`` — and ``bool("false")`` is ``True``. A consumer that reads the value and tests
it directly (``if cfg.get("x"):``) therefore sees a *disabled* flag as *enabled*. This has
bitten the codebase repeatedly, which is why ~14 near-identical ``_coerce_bool`` / ``_truthy``
/ ``_as_bool`` helpers grew up across the tree — with **three incompatible truth tables**
(whitelist-truthy, blacklist-falsy, tri-state-with-default). That divergence means
``navig config set x on`` can resolve differently depending on which subsystem reads ``x``.

``coerce_bool`` is the one place to fix that. New config-boolean reads should use it; the
existing scattered helpers are a documented consolidation follow-up (see the CLAUDE.md
sharp-edge note) — they are NOT swept here because their differing truth tables make a blind
replacement a behaviour change.

The truth table is the union the scattered helpers collectively relied on:

    True  ← real ``True`` · non-zero numbers · "1" "true" "yes" "on" "t" "y"
    False ← real ``False`` · zero · "0" "false" "no" "off" "f" "n" "" (empty)
    None  → *default*
    any other string → *default*  (an unrecognised token is not silently "truthy")

All string matching is case-insensitive and whitespace-trimmed.
"""

from __future__ import annotations

import re
from typing import Any

__all__ = ["coerce_bool", "coerce_fail_closed", "coerce_int"]

# Case-folded token sets. Kept as frozensets for O(1) membership and immutability.
_TRUE_TOKENS = frozenset({"1", "true", "yes", "on", "t", "y"})
_FALSE_TOKENS = frozenset({"0", "false", "no", "off", "f", "n", ""})


def coerce_int(value: Any, default: int, *, minimum: int | None = None) -> int:
    """Coerce a config / env / JSON value to ``int``, tolerating the string forms
    ``navig config set`` stores.

    The bool sibling below exists because ``bool("false")`` is True. This one exists
    for a sharper reason: an int read raw does not merely behave wrongly, it RAISES
    at the point of use, far from the config that caused it. Measured on
    ``approval.timeout_seconds``, which was read with a bare
    ``approval_cfg.get("timeout_seconds", 120)``::

        approval.timeout_seconds = "600"
          -> timedelta(seconds="600")        TypeError
          -> asyncio.wait_for(timeout="600") TypeError

    So the ONE knob that could lengthen an approval window instead disabled
    approvals entirely for anyone who touched it.

    Anything unparseable returns *default* rather than raising: a malformed setting
    must not be able to wedge the subsystem it configures — the same rule the xdist
    worker override follows.
    """
    if isinstance(value, bool):  # bool is an int subclass; almost never intended here
        return default
    try:
        if isinstance(value, int):
            out = value
        elif isinstance(value, float):
            # YAML/JSON hand back `600.0` as a float; `int("600.0")` would reject it
            # and silently substitute the default for a valid override.
            if not value.is_integer():
                return default
            out = int(value)
        else:
            text = str(value).strip()
            try:
                out = int(text)
            except ValueError:
                number = float(text)  # "600.0" as stored by `navig config set`
                if not number.is_integer():
                    return default
                out = int(number)
    except (TypeError, ValueError, AttributeError, OverflowError):
        return default
    if minimum is not None and out < minimum:
        return default
    return out


def coerce_bool(value: Any, default: bool = False) -> bool:
    """Coerce a config / env / JSON value to ``bool``, tolerating the string forms
    ``navig config set`` stores.

    Args:
        value: The raw value — a real bool, ``None``, a number, or a string token.
        default: Returned for ``None`` and for unrecognised strings, so an ambiguous
            value never silently flips to ``True`` (the exact ``bool("false")`` trap).

    Returns:
        The coerced boolean.

    Examples:
        >>> coerce_bool("false")      # the footgun the whole module exists for
        False
        >>> coerce_bool("on")
        True
        >>> coerce_bool(None, default=True)
        True
        >>> coerce_bool("maybe", default=False)   # unknown token → default, not True
        False
    """
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    # Real numbers (and numeric bools already handled above): 0 → False, else True.
    if isinstance(value, (int, float)):
        return bool(value)
    token = str(value).strip().lower()
    if token in _TRUE_TOKENS:
        return True
    if token in _FALSE_TOKENS:
        return False
    return default


def coerce_fail_closed(value: Any) -> bool:
    """A security switch that stays ON unless it is explicitly turned off.

    :func:`coerce_bool` maps ``""`` to False, which is right for a feature toggle and
    wrong for ``require_auth``: an accidentally empty YAML/CLI value would open the bot
    to everyone. Here ``None``, empty / whitespace-only and unrecognised values all
    resolve to True; only an explicit false token (``False``, ``0``, "false", "off" …)
    turns the switch off.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return True
    return coerce_bool(value, default=True)


def coerce_id_set(value: Any) -> tuple[set[int], bool]:
    """Parse a config-supplied collection of numeric ids into ``(ids, was_present)``.

    The sibling of :func:`coerce_bool`, for the same root cause. Telegram user and
    chat ids arrive from the API as **ints**, but an allowlist comes from config,
    where the operator can only produce strings:

        allowed_users: ["12345"]     ->  {'12345'}                  never matches
        navig config set … 12345     ->  set("12345") is            never matches
                                          {'1','2','3','4','5'}
        allowed_users: [12345]       ->  {12345}                    matches

    Only the unquoted-YAML-integer spelling worked, so the operator's own id failed
    the check and the bot ignored them / the deck locked them out — while the config
    plainly listed the id. Accepts ints, quoted strings, a bare string, and
    comma/space-separated lists; negative ids (Telegram groups) included.

    ``was_present`` reports whether the operator supplied ANYTHING, separately from
    whether any of it parsed. Callers that treat an empty allowlist as "no
    restriction" need that distinction: collapsing *configured but unusable* into
    *unset* turns a typo into an open door. Callers whose empty means "deny all" can
    ignore it.

    Unparseable entries are returned in neither set — the caller is expected to
    report them, since a dropped id is a person who cannot get in.
    """
    if value is None:
        return set(), False
    if isinstance(value, (str, bytes)):
        text = value.decode() if isinstance(value, bytes) else value
        items: list[Any] = [part for part in re.split(r"[,\s]+", text.strip()) if part]
    elif isinstance(value, bool):
        # bool is an int subclass; a boolean here is a config mistake, not an id. It is
        # still PRESENT: `allowed_users: true` must deny, never read as "no allowlist".
        return set(), True
    elif isinstance(value, int):
        items = [value]
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        # An unsupported shape (a dict, a float, …) was written by someone meaning to
        # restrict access: configured, nothing usable — fail closed.
        return set(), True

    ids: set[int] = set()
    for item in items:
        try:
            ids.add(int(str(item).strip()))
        except (TypeError, ValueError):
            continue
    return ids, bool(items)


def coerce_id_rejects(value: Any) -> list[str]:
    """The entries :func:`coerce_id_set` could not parse, for reporting.

    A value of an unsupported type (a bool, a dict, …) is reported whole: nothing in it
    could be used, and the caller fails closed on it.
    """
    if value is None:
        return []
    if isinstance(value, (str, bytes)):
        text = value.decode() if isinstance(value, bytes) else value
        items: list[Any] = [part for part in re.split(r"[,\s]+", text.strip()) if part]
    elif isinstance(value, bool):
        return [repr(value)[:40]]
    elif isinstance(value, int):
        return []
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        return [repr(value)[:40]]

    bad: list[str] = []
    for item in items:
        try:
            int(str(item).strip())
        except (TypeError, ValueError):
            bad.append(str(item)[:40])
    return bad
