"""“Lights off, and start the vacuum” must reach a model that has the home tools.

``plugins/navig-home`` registers its tools under a ``home`` toolset, and an unselected
toolset ships nothing (see ``test_devnet_reaches_default_turns.py``)."""

from __future__ import annotations

import pytest

from navig.agent.conv.agent import default_turn_toolsets


@pytest.mark.parametrize("message", [
    "I'm leaving. Lights off, and start the vacuum",
    "good night", "dim the lamp to 20%", "pause the TV", "is the washing machine done?",
    "say dinner is ready on the speakers", "run the movie scene",
    "je pars, éteins les lumières", "lance l'aspirateur", "bonne nuit", "lance la scène Film",
    "выключи свет", "запусти пылесос", "я ухожу", "запусти сцену Кино",
])
def test_a_sentence_about_the_home_gets_its_tools(message: str) -> None:
    assert default_turn_toolsets(message).count("home") == 1


@pytest.mark.parametrize("message", [
    "hello", "summarize what we decided", "use a light theme on the home page",
    "read notes/todo.md", "restart nginx on the server",
])
def test_other_messages_do_not_pay_for_them(message: str) -> None:
    assert "home" not in default_turn_toolsets(message)
