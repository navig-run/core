"""Every locale key a Telegram module looks up exists in en, ru AND fr.

The literal-string guard (`test_telegram_cards_are_localized.py`) cannot see this
defect: a card that calls ``_t("plans.title") or "Plans"`` passes it, because the
English sits behind a lookup. But when the key is in no locale file, the lookup
misses in every language and the English fallback is what a Russian operator reads.
Measured 2026-12-14: about 450 such keys across a dozen cards (plans, poll,
providers, routing, help, lang, kill, model list, nettools…) — the cards had been
"localized" in code and English on screen.

So this reads the lookups, not the literals: every call to a translator helper
(``t``, ``_t``, ``_tr``, ``_loc``, ``pool``, ``pick``) whose first argument is a
constant dotted key must name a key present in all three locales. Body tracking
keeps its own catalog (``navig/telegram/body_locales``) and is checked against it.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from navig import telegram as telegram_pkg
from navig.gateway.channels import telegram_extensions

pytestmark = pytest.mark.unit

TELEGRAM_DIR = Path(telegram_pkg.__file__).parent
CHANNELS_DIR = Path(telegram_extensions.__file__).parent
SHARED = TELEGRAM_DIR.parent / "locales"
BODY = TELEGRAM_DIR / "body_locales"
LANGS = ("en", "ru", "fr")

#: Helper names that resolve a locale key. ``_loc`` and the review card's ``_t``
#: prefix ``tg.``; that is handled below.
LOOKUPS = {"t", "_t", "_tr", "_loc", "pool", "pick"}


def _catalog(root: Path) -> dict[str, set[str]]:
    return {lang: set(json.loads((root / f"{lang}.json").read_text(encoding="utf-8"))) for lang in LANGS}


def _modules() -> list[Path]:
    return sorted(
        [p for p in TELEGRAM_DIR.glob("*.py") if p.name != "__init__.py"]
        + list(CHANNELS_DIR.glob("telegram*.py"))
    )


def _lookups(path: Path) -> list[tuple[int, str, str]]:
    """(line, receiver, key) for every translator call with a constant dotted key."""
    out = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        first = node.args[0]
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name not in LOOKUPS:
            continue
        key = first.value
        if "." not in key or " " in key or key.startswith("."):
            continue
        receiver = func.value.id if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) else ""
        out.append((node.lineno, receiver, key))
    return out


def _candidates(path: Path, receiver: str, key: str) -> list[str]:
    """The catalog keys a lookup may resolve to: the key itself, or ``tg.``-prefixed
    for the review card's helpers, which add the prefix themselves."""
    if path.name == "review_card.py" and not key.startswith("tg."):
        return [f"tg.{key}", key]
    return [key]


@pytest.fixture(scope="module")
def findings() -> dict[str, object]:
    shared, body = _catalog(SHARED), _catalog(BODY)
    missing: list[str] = []
    seen = 0
    for path in _modules():
        for line, receiver, key in _lookups(path):
            seen += 1
            uses_body = receiver == "ba" or path.name == "body_actions.py"
            catalog = body if uses_body else shared
            names = _candidates(path, receiver, key)
            for lang in LANGS:
                if not any(n in catalog[lang] for n in names):
                    missing.append(f"{path.name}:{line}: {key!r} not in {lang}.json")
    return {"missing": missing, "seen": seen}


def test_every_looked_up_key_exists_in_every_language(findings) -> None:
    missing = findings["missing"]
    assert not missing, (
        "these keys are looked up but absent, so the operator reads the English "
        "fallback in every language — add them to navig/locales/{en,ru,fr}.json:\n  "
        + "\n  ".join(missing[:60])
    )


def test_the_scan_found_the_lookups(findings) -> None:
    """Anti-vacuity: measured ~1,900 lookups on 2026-12-14; a renamed helper or a
    moved directory would make the assertion above pass over nothing."""
    assert findings["seen"] >= 800, f"only {findings['seen']} locale lookups seen"


def test_the_rule_catches_a_missing_key(tmp_path: Path) -> None:
    sample = tmp_path / "sample_card.py"
    sample.write_text(
        "def render():\n"
        "    return _t('sample.never_written') or 'Sample'\n",
        encoding="utf-8",
    )
    (line, _receiver, key), = _lookups(sample)
    assert key == "sample.never_written" and line == 2
    assert key not in _catalog(SHARED)["en"]
