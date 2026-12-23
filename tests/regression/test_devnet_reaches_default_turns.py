"""The DevNet tools must reach a NORMAL turn — an unselected toolset ships nothing.

``plugins/navig-devnet`` registers net_dns / net_ssl / net_whois / net_http /
net_crawl / net_api_discover under an isolated ``devnet`` toolset, and every
route into a turn's tool list missed it: ``ConversationalAgent.run_agentic()``
defaults to ``core``, ``MODE_TOOLSET_HINTS`` never names ``devnet``, no tier adds
it and it is not in ``_ALWAYS_ON_TOOLSETS``. ``get_openai_schemas()`` then keeps
only entries whose toolset was selected, so "inspect example.com's certificate"
was offered NOTHING that can read a certificate — the advertised tools existed,
were tested, and were unreachable.

Two halves, both required:

  * the intent rule routes a network question to ``devnet`` (this file), and
  * the per-space module gate still drops it when the space turns the devnet
    module off — the same ``disabled_surfaces("toolset")`` expression
    ``run_agentic`` applies, asserted here against the real registry so routing
    and gate are pinned together (membership of the gate itself is separately
    pinned by ``tests/modules/test_registry_per_space.py``).
"""

from __future__ import annotations

import json
from pathlib import Path

import navig.modules.registry as reg_mod
from navig.agent.conv.agent import default_turn_toolsets
from navig.modules.registry import ModuleDef, ModuleKind, ModuleRegistry

# One per vocabulary class _MESSAGE_WANTS_DEVNET claims to cover.
NETWORK_QUESTIONS = [
    "inspect example.com's certificate",
    "what does the TLS cert on example.com say?",
    "check example.com's DNS and the nameservers behind it",
    "whois example.com",
    "crawl https://example.com and list the pages it links to",
    "find the OpenAPI spec for api.example.com",
]


def test_a_network_question_reaches_devnet() -> None:
    for message in NETWORK_QUESTIONS:
        assert "devnet" in default_turn_toolsets(message), (
            f"no devnet toolset for {message!r} — the model is offered no network tool"
        )


def test_a_message_that_wants_nothing_network_does_not_pay_for_it() -> None:
    for message in ("hello", "thanks", "summarize what we decided", "read notes/todo.md"):
        assert "devnet" not in default_turn_toolsets(message), message


def test_an_explicit_devnet_is_not_listed_twice() -> None:
    toolsets = default_turn_toolsets("inspect example.com's certificate", toolset="devnet")
    assert toolsets.count("devnet") == 1


def test_a_space_with_the_module_off_drops_the_routed_toolset(tmp_path: Path) -> None:
    """Routing must not override the per-space gate — the composed result is the
    one ``run_agentic`` hands to ``get_openai_schemas``."""
    reg = ModuleRegistry().discover()
    reg._defs["devnet"] = ModuleDef(
        id="devnet",
        label="DevNet",
        description="",
        kind=ModuleKind.PLUGIN,
        default_enabled=True,
        surfaces=["toolset:devnet", "cli:net"],
    )

    def space(modules_disabled: list[str]) -> Path:
        root = tmp_path / f"ws-{modules_disabled[0]}"
        nav = root / ".navig"
        nav.mkdir(parents=True, exist_ok=True)
        (nav / "space.json").write_text(
            json.dumps({"id": root.name, "modules_disabled": modules_disabled}, indent=2) + "\n",
            encoding="utf-8",
        )
        return root

    reg_mod._SPACE_OVR_CACHE.clear()
    routed = default_turn_toolsets("inspect example.com's certificate")
    assert "devnet" in routed

    off = reg.disabled_surfaces("toolset", space_dir=space(["devnet"]))
    offered = [t for t in routed if t not in off]
    assert "devnet" not in offered, "a space that turned devnet off still gets its tools"

    reg_mod._SPACE_OVR_CACHE.clear()
    on = reg.disabled_surfaces("toolset", space_dir=space(["finance"]))
    assert "devnet" in [t for t in routed if t not in on]
    reg_mod._SPACE_OVR_CACHE.clear()
