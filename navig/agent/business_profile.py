"""Read a business owner's own description into a PROPOSED business profile.

"I run a plumbing company in Montpellier with five employees…" → industry, locations,
team size, goals. The result is a proposal the owner reviews and corrects before
anything is stored (:func:`navig.onboarding.journey.answer` stores only what they
confirm); nothing here writes, and nothing here chooses an action.

Two guards keep the model from inventing a business:

* the reply is parsed as JSON and passed through
  :func:`navig.onboarding.journey.normalize_profile` — unknown keys are dropped;
* a NAME the owner did not write is dropped: the company name, every location and
  every tool must appear in their text (case- and accent-insensitive). Industry and
  goals are classifications, so they may be phrased differently — that is the point.

No AI connection → :class:`ProfileUnavailable`; the surfaces then show the form.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any

_log = logging.getLogger(__name__)

MAX_INPUT_CHARS = 2000

_PROMPT = """You turn a business owner's description into JSON. Use ONLY facts they stated.
Leave out any field they did not mention. Never guess a name, place, number or tool.

Fields (all optional):
  company_name  text, only if they named the business
  industry      short lowercase phrase in English, e.g. "plumbing", "it services", "restaurant"
  country       country name in English, only if stated or implied by a named city
  timezone      IANA zone (e.g. Europe/Paris), only when the location makes it certain
  team_size     whole number of people, only if they gave one
  locations     list of places they named
  goals         list of short English phrases: what they want NAVIG to help with
  tools         list of software or services they named
  channels      list from: email, telegram, phone, sms, whatsapp — only ones they named

Reply with the JSON object only.

Description:
---
{text}
---"""

_NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "twelve": 12, "fifteen": 15, "twenty": 20,
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "sept": 7,
    "huit": 8, "neuf": 9, "dix": 10, "douze": 12, "quinze": 15, "vingt": 20,
    "один": 1, "два": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7,
    "восемь": 8, "девять": 9, "десять": 10,
}


class ProfileUnavailable(RuntimeError):
    """No AI could read the description; the caller offers the form instead."""


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


def _stated(value: str, source: str) -> bool:
    v = _fold(value).strip()
    return bool(v) and v in source


def _numbers_in(text: str) -> set[int]:
    found = {int(n) for n in re.findall(r"\b\d{1,6}\b", text)}
    words = set(re.findall(r"\w+", text))
    found |= {n for w, n in _NUMBER_WORDS.items() if w in words}
    return found


def ground(proposal: dict[str, Any], text: str) -> tuple[dict[str, Any], list[str]]:
    """Drop every proposed name or number the owner's text does not contain.

    Returns the grounded proposal and the names of the fields that were dropped, so the
    surface can say "I could not find X in what you wrote" instead of silently losing it.
    """
    source = _fold(text)
    out = dict(proposal)
    dropped: list[str] = []
    if "company_name" in out and not _stated(out["company_name"], source):
        out.pop("company_name")
        dropped.append("company_name")
    for key in ("locations", "tools"):
        if key in out:
            kept = [v for v in out[key] if _stated(v, source)]
            if len(kept) != len(out[key]):
                dropped.append(key)
            if kept:
                out[key] = kept
            else:
                out.pop(key)
    if "team_size" in out and out["team_size"] not in _numbers_in(source):
        out.pop("team_size")
        dropped.append("team_size")
    return out, dropped


def _parse_json(content: str) -> dict[str, Any]:
    content = content.strip()
    fence = re.search(r"\{.*\}", content, re.S)
    if not fence:
        raise ValueError("no JSON object in the reply")
    data = json.loads(fence.group(0))
    if not isinstance(data, dict):
        raise ValueError("the reply is not an object")
    return data


def interpret(text: str, *, llm=None) -> dict[str, Any]:
    """Propose a business profile from *text*. Returns ``{profile, dropped, model}``.

    Raises :class:`ProfileUnavailable` when no model answers or the answer is unusable;
    :class:`ValueError` for empty or oversized input.
    """
    from navig.onboarding.journey import JourneyError, normalize_profile  # noqa: PLC0415

    text = (text or "").strip()
    if not text:
        raise ValueError("describe your business first")
    if len(text) > MAX_INPUT_CHARS:
        raise ValueError(f"keep the description under {MAX_INPUT_CHARS} characters")
    if llm is None:
        from navig.llm.generate import run_llm as llm  # noqa: PLC0415
    try:
        result = llm([{"role": "user", "content": _PROMPT.format(text=text)}],
                     temperature=0.0, max_tokens=500, timeout=30.0)
    except Exception as exc:  # noqa: BLE001 — any provider failure means "use the form"
        _log.info("business profile: no model answered: %s", type(exc).__name__)
        raise ProfileUnavailable("no AI connection answered") from exc
    content = getattr(result, "content", "") or ""
    try:
        raw = _parse_json(content)
        # Drop invalid fields one at a time rather than losing the whole proposal.
        profile: dict[str, Any] = {}
        for key, value in raw.items():
            try:
                profile.update(normalize_profile({key: value}))
            except JourneyError:
                continue
    except (ValueError, json.JSONDecodeError) as exc:
        raise ProfileUnavailable("the AI's answer could not be read") from exc
    grounded, dropped = ground(profile, text)
    return {"profile": grounded, "dropped": dropped, "model": getattr(result, "model", "") or None}
