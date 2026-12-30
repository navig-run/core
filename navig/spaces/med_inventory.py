"""Medicine inventory: the ``pharmacy/data/inventory.json`` a space owns.

The sibling of :mod:`navig.spaces.body_metrics`, ported from the space's own
``med`` CLI so both tools read and write one file.

The file is a JSON list of objects, written the way ``JSON.stringify(x, null, 2)``
writes it (two-space indent, raw non-ASCII, LF, trailing newline). Entries are kept
as the plain dicts they were read as, so a field this module has never heard of
survives a round-trip. A file that exists but cannot be read or parsed raises
:class:`InventoryReadError` and is never written over.

This is a personal organizer, not medical advice: it reports what is recorded.
Nothing here computes or suggests a dose.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from navig.platform.paths import invocation_cwd, resolve_user_path

PHARMACY_DIR = "pharmacy"
INVENTORY_FILE = "inventory.json"
SYMPTOMS_FILE = "symptoms.json"

#: Default window for "expiring soon", in days.
SOON_DAYS = 90

DISCLAIMER = (
    "This is a personal organizer, not medical advice. Check doses on the box; "
    "for serious symptoms, children, pregnancy or prescription meds, ask a "
    "pharmacist or doctor."
)

_EXPIRY_RE = re.compile(r"^\s*(\d{4})(?:-(\d{1,2})(?:-(\d{1,2})(?:[T ].*)?)?)?\s*$")


class InventoryError(Exception):
    """An inventory operation that was refused. Nothing was written."""


class InventoryReadError(InventoryError):
    """The inventory exists but could not be read, so it must not be replaced."""


Item = dict[str, Any]


# ── locating the file ─────────────────────────────────────────────────────────


def _candidates(root: Path) -> list[Path]:
    found = [
        root / PHARMACY_DIR / "data" / INVENTORY_FILE,
        root / "health" / PHARMACY_DIR / "data" / INVENTORY_FILE,
    ]
    if root.name == PHARMACY_DIR:
        found.insert(0, root / "data" / INVENTORY_FILE)
    return found


def _existing(root: Path) -> Path | None:
    return next((p for p in _candidates(root) if p.exists()), None)


def _new_path(root: Path) -> Path:
    """Where a first entry goes under *root* when there is no inventory yet."""
    if root.name == PHARMACY_DIR:
        return root / "data" / INVENTORY_FILE
    base = root / "health" if (root / "health").is_dir() else root
    return base / PHARMACY_DIR / "data" / INVENTORY_FILE


def _registered_inventories() -> dict[str, Path]:
    """``space id -> inventory`` for registered spaces that have one, each file once."""
    from navig.spaces.relations import registered_spaces  # noqa: PLC0415

    found: dict[str, Path] = {}
    seen: set[str] = set()
    for space_id, root in registered_spaces().items():
        path = _existing(root)
        if path is None:
            continue
        key = os.path.normcase(str(path.resolve()))
        if key not in seen:
            seen.add(key)
            found[space_id] = path
    return found


def inventory_path(space: str | None = None) -> Path:
    """Locate the inventory.json this invocation means.

    Same order as :func:`navig.spaces.body_metrics.metrics_path`: *space* (a space
    id, a folder or a ``.json`` file) wins, then the invocation directory **if it already
    holds an inventory**, then the active space. A *space* that is none of them is
    refused, so a mistyped name cannot start a second inventory somewhere else.

    When neither the directory nor the active space has an inventory, the one
    registered space that does is used. Otherwise a command run while another space is
    active reports an empty cabinet, and ``add`` starts a second one there. Several
    such spaces are refused by name: guessing could change the wrong list.
    """
    if space:
        target = resolve_user_path(space)
        if target.suffix.lower() == ".json":
            return target
        if not target.is_dir():
            from navig.spaces.relations import registered_spaces  # noqa: PLC0415

            named = registered_spaces().get(space)
            if named is None or not named.is_dir():
                raise InventoryError(f"--space is not a space, a folder or a .json file: {space}")
            target = named
        return _existing(target) or _new_path(target)

    here = _existing(invocation_cwd())
    if here is not None:
        return here

    from navig.spaces.active import get_active_working_dir  # noqa: PLC0415

    root = get_active_working_dir()
    if (active := _existing(root)) is not None:
        return active

    elsewhere = _registered_inventories()
    if len(elsewhere) > 1:
        raise InventoryError(
            f"several spaces hold an inventory: {', '.join(sorted(elsewhere))}. "
            "Choose one with --space."
        )
    return next(iter(elsewhere.values()), None) or _new_path(root)


# ── reading and writing ───────────────────────────────────────────────────────


def read_inventory(path: Path) -> list[Item]:
    """Return the entries in *path*; a missing or blank file is an empty list."""
    if not path.exists():
        return []

    from navig.core.yaml_io import read_text_retrying  # noqa: PLC0415

    try:
        text = read_text_retrying(path, encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise InventoryReadError(f"{path} exists but could not be read: {exc}") from exc

    if not text.strip():
        return []

    try:
        data = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise InventoryReadError(f"{path} exists but is not valid JSON: {exc}") from exc

    if not isinstance(data, list) or not all(isinstance(i, dict) for i in data):
        raise InventoryReadError(f"{path} is not a list of medicine entries.")
    return data


def write_inventory(path: Path, items: list[Item], *, allow_shrink: bool = False) -> None:
    """Write the whole file atomically, refusing to lose entries by accident."""
    if not allow_shrink:
        existing = read_inventory(path)
        if len(items) < len(existing):
            raise InventoryReadError(
                f"refusing to write {len(items)} entries over {len(existing)} in {path}."
            )

    try:
        text = json.dumps(items, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        text.encode("utf-8")
    except ValueError as exc:
        raise InventoryError(f"the inventory cannot be saved as JSON: {exc}") from exc

    from navig.core.yaml_io import atomic_write_text  # noqa: PLC0415

    atomic_write_text(path, text, encoding="utf-8", newline="")


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Serialise one read-modify-write of *path* across NAVIG processes.

    The lock file lives in the NAVIG data dir, not in the space folder.
    """
    from navig.core.yaml_io import file_lock  # noqa: PLC0415
    from navig.platform import paths  # noqa: PLC0415

    key = hashlib.sha256(os.path.normcase(str(path.resolve())).encode("utf-8"))
    with file_lock(paths.data_dir() / "locks" / f"meds-{key.hexdigest()[:16]}"):
        yield


# ── expiry ────────────────────────────────────────────────────────────────────


def parse_expiry(value: object) -> date | None:
    """The last day *value* (``YYYY``, ``YYYY-MM``, ``YYYY-MM-DD``) is good for.

    An overflowing month or day rolls forward, as the source CLI does. Anything
    that is not one of the three shapes is ``None``.
    """
    match = _EXPIRY_RE.match(str(value or ""))
    if not match:
        return None
    year, month, day = (int(g) if g else 0 for g in match.groups())
    try:
        if day:
            return _month_start(year, month or 1) + timedelta(days=day - 1)
        if month:
            return _month_start(year, month + 1) - timedelta(days=1)
        return date(year, 12, 31)
    except (ValueError, OverflowError):
        return None


def _month_start(year: int, month: int) -> date:
    extra, index = divmod(month - 1, 12)
    return date(year + extra, index + 1, 1)


def validate_expiry(value: str) -> str:
    """Return *value* if it names a real date; refuse it otherwise."""
    if not value:
        return ""
    match = re.fullmatch(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?", value)
    if match:
        year, month, day = match.groups()
        try:
            date(int(year), int(month or 1), int(day or 1))
        except ValueError:
            pass
        else:
            return value
    raise InventoryError(f"expiry must be YYYY, YYYY-MM or YYYY-MM-DD, got {value!r}")


def expiry_status(
    item: Item, *, today: date | None = None, soon_days: int = SOON_DAYS
) -> dict[str, Any]:
    """``{"state": expired|soon|ok|unknown, "days": int | None}``, in calendar days."""
    last = parse_expiry(item.get("expiry"))
    if last is None:
        return {"state": "unknown", "days": None}
    days = (last - (today or date.today())).days
    if days < 0:
        return {"state": "expired", "days": days}
    return {"state": "soon" if days <= soon_days else "ok", "days": days}


def by_expiry(items: list[Item], *, today: date | None = None) -> list[tuple[Item, dict]]:
    """Every entry with its status, soonest first, undated last."""
    rows = [(item, expiry_status(item, today=today)) for item in items]
    return sorted(rows, key=lambda r: 10**9 if r[1]["days"] is None else r[1]["days"])


def expiring(
    items: list[Item], days: int = SOON_DAYS, *, today: date | None = None
) -> list[tuple[Item, dict]]:
    """Entries already expired or expiring within *days*, soonest first."""
    rows = [(item, expiry_status(item, today=today, soon_days=days)) for item in items]
    due = [r for r in rows if r[1]["state"] in ("expired", "soon")]
    return sorted(due, key=lambda r: r[1]["days"])


def counts(items: list[Item], *, today: date | None = None) -> dict[str, int]:
    """How many entries are in each expiry state."""
    total = {"expired": 0, "soon": 0, "ok": 0, "unknown": 0}
    for item in items:
        total[expiry_status(item, today=today)["state"]] += 1
    return total


# ── searching ─────────────────────────────────────────────────────────────────


def load_synonyms(inventory: Path) -> tuple[dict[str, list[str]], str | None]:
    """``(synonyms, problem)`` from the ``symptoms.json`` beside *inventory*.

    The file is optional and never written. When it is unreadable the search still
    runs without synonyms, and *problem* says so.
    """
    path = inventory.parent / SYMPTOMS_FILE
    if not path.exists():
        return {}, None

    from navig.core.yaml_io import read_text_retrying  # noqa: PLC0415

    try:
        data = json.loads(read_text_retrying(path, encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError) as exc:
        return {}, f"synonyms not used, could not read {path}: {exc}"
    if not isinstance(data, dict):
        return {}, f"synonyms not used, {path} is not an object"
    return {
        str(tag): [str(s) for s in words] for tag, words in data.items() if isinstance(words, list)
    }, None


def _expand_terms(query: str, synonyms: dict[str, list[str]]) -> list[str]:
    q = query.lower().strip()
    terms = dict.fromkeys(t for t in re.split(r"[\s,+]+", q) if t)
    for tag, words in synonyms.items():
        every = [s.lower() for s in (tag, *words)]
        if any(s in terms or (" " in s and s in q) for s in every):
            terms[tag] = None
    return list(terms)


def as_list(value: object) -> list[str]:
    """A ``for`` / ``warnings`` value as a list, tolerating a hand-written string."""
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)] if value else []


def search(
    items: list[Item],
    query: str,
    *,
    synonyms: dict[str, list[str]] | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Entries matching a name or a symptom, best match first.

    A term equal to one of the entry's ``for`` tags scores 2; a term of three or
    more characters found in its tags, ingredient or brand scores 1.
    """
    terms = _expand_terms(query, synonyms or {})
    results = []
    for item in items:
        tags = [t.lower() for t in as_list(item.get("for"))]
        haystack = " ".join(
            [*tags, str(item.get("ingredient") or ""), str(item.get("brand") or "")]
        ).lower()
        score, matched = 0, []
        for term in terms:
            if term in tags:
                score += 2
            elif len(term) > 2 and term in haystack:
                score += 1
            else:
                continue
            matched.append(term)
        if score:
            status = expiry_status(item, today=today)
            results.append({"item": item, "score": score, "matched": matched, "status": status})
    return sorted(results, key=lambda r: -r["score"])


# ── changing the inventory ────────────────────────────────────────────────────


def find_by_id(items: list[Item], item_id: str) -> Item | None:
    return next((i for i in items if i.get("id") == item_id), None)


def get_item(items: list[Item], item_id: str) -> Item:
    item = find_by_id(items, item_id)
    if item is None:
        raise InventoryError(f'No entry with id "{item_id}". See: navig body meds list')
    return item


def _slug(text: str) -> str:
    return re.sub(r"^-|-$", "", re.sub(r"[^a-z0-9]+", "-", text.lower()))


def make_id(item: Item, items: list[Item]) -> str:
    """A unique id from the ingredient (or brand) and strength."""
    name = item.get("ingredient") or item.get("brand") or "med"
    base = _slug(f"{name}-{item.get('strength') or ''}") or "med"
    taken = {i.get("id") for i in items}
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def _number(value: float) -> int | float:
    return int(value) if float(value).is_integer() else value


def add_item(path: Path, fields: Item, item_id: str | None = None) -> Item:
    """Append one entry and return it."""
    item: Item = {
        "brand": "",
        "ingredient": "",
        "form": "",
        "strength": "",
        "for": [],
        "dose": "",
        "expiry": "",
        "quantity": None,
        "unit": "",
        "location": "",
        "rx": False,
        "warnings": [],
        "photo": "",
        "notes": "",
    }
    item.update(fields)
    if not item["brand"] and not item["ingredient"]:
        raise InventoryError("Need at least --name (brand) or --ingredient.")
    item["expiry"] = validate_expiry(item["expiry"])
    quantity = item["quantity"]
    if quantity is not None:
        if not math.isfinite(quantity) or quantity < 0:
            raise InventoryError("--qty must be zero or more.")
        item["quantity"] = _number(quantity)

    with _locked(path):
        items = read_inventory(path)
        if item_id and find_by_id(items, item_id) is not None:
            raise InventoryError(f'An entry with id "{item_id}" already exists.')
        item["id"] = item_id or make_id(item, items)
        items.append(item)
        write_inventory(path, items)
    return item


def use_item(path: Path, item_id: str, amount: float = 1) -> Item:
    """Take *amount* off the stock of one entry, never below zero."""
    if not math.isfinite(amount) or amount <= 0:
        raise InventoryError("--qty must be more than zero.")
    with _locked(path):
        items = read_inventory(path)
        item = get_item(items, item_id)
        try:
            stock = float(item.get("quantity"))
        except (TypeError, ValueError):
            stock = math.nan
        if not math.isfinite(stock):
            raise InventoryError(
                f'"{item_id}" has no recorded quantity, so there is nothing to count down.'
            )
        item["quantity"] = _number(max(0.0, stock - amount))
        write_inventory(path, items)
    return item


def remove_item(path: Path, item_id: str) -> list[Item]:
    """Delete every entry with *item_id* and return what was removed."""
    with _locked(path):
        items = read_inventory(path)
        get_item(items, item_id)
        removed = [i for i in items if i.get("id") == item_id]
        write_inventory(path, [i for i in items if i.get("id") != item_id], allow_shrink=True)
    return removed
