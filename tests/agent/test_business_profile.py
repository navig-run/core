"""The AI reads a description into a PROPOSAL; names it did not read are dropped."""

from __future__ import annotations

import json
import types

import pytest

from navig.agent import business_profile
from navig.agent.business_profile import ProfileUnavailable, ground, interpret

TEXT = ("I run a plumbing company in Montpellier with five employees. We have three vans "
        "and I want to organize appointments, customers and interventions.")


def _llm(payload):
    def _call(messages, **kwargs):
        assert kwargs["temperature"] == 0.0
        content = payload if isinstance(payload, str) else json.dumps(payload)
        return types.SimpleNamespace(content=content, model="fake")
    return _call


def test_stated_facts_survive_and_invented_ones_are_dropped():
    out = interpret(TEXT, llm=_llm({
        "company_name": "Dupont Plomberie",          # never written by the owner
        "industry": "plumbing",
        "team_size": 5,
        "locations": ["Montpellier", "Nîmes"],        # Nîmes invented
        "tools": ["Excel"],                           # invented
        "goals": ["appointments", "customer management"],
        "favourite_colour": "blue",                   # not a profile field
    }))
    prof = out["profile"]
    assert prof == {"industry": "plumbing", "team_size": 5, "locations": ["Montpellier"],
                    "goals": ["appointments", "customer management"]}
    assert set(out["dropped"]) == {"company_name", "locations", "tools"}


def test_a_number_the_owner_did_not_give_is_dropped():
    prof, dropped = ground({"team_size": 12}, TEXT)
    assert "team_size" not in prof and dropped == ["team_size"]


def test_accents_and_case_do_not_defeat_grounding():
    prof, _ = ground({"locations": ["sete"]}, "Nous sommes à Sète.")
    assert prof["locations"] == ["sete"]


@pytest.mark.parametrize("llm", [
    _llm("I think it's a plumbing company"),
    _llm([1, 2]),
])
def test_an_unreadable_answer_means_use_the_form(llm):
    with pytest.raises(ProfileUnavailable):
        interpret(TEXT, llm=llm)


def test_no_model_means_use_the_form():
    def _down(*_a, **_k):
        raise ConnectionError("no provider")

    with pytest.raises(ProfileUnavailable):
        interpret(TEXT, llm=_down)


def test_input_bounds():
    with pytest.raises(ValueError):
        interpret("   ", llm=_llm({}))
    with pytest.raises(ValueError):
        interpret("x" * (business_profile.MAX_INPUT_CHARS + 1), llm=_llm({}))
