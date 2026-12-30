"""Search across spaces: finds from anywhere, says when it was limited, keeps private areas private."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from navig.spaces import linked_context as lc
from navig.spaces import search as engine
from navig.spaces.search import search_spaces


@pytest.fixture
def spaces(tmp_path: Path, monkeypatch) -> dict[str, Path]:
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    files = {
        "human/health/ops/blood.md": "# Анализы крови\n\nСдать анализы утром, ferritin отдельно.\n",
        "human/docs/plan.md": "# Plan\n\nBuy running shoes.\n",
        "company/docs/invoices.md": "# Invoices\n\nUnpaid invoices are listed here.\n",
        "company/finance/tax.md": "unpaid invoices",
        "company/node_modules/x/README.md": "unpaid invoices",
        "company/.navig/plans/NOW.md": "unpaid invoices follow-up",
        "company/.navig/cache/c.md": "unpaid invoices",
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return {"human": tmp_path / "human", "company": tmp_path / "company"}


def test_finds_the_right_space_and_line(spaces):
    hit = search_spaces("unpaid invoice", spaces=spaces).hits[0]
    assert (hit.space, hit.rel, hit.line, hit.title) == ("company", "docs/invoices.md", 3, "Invoices")


def test_skips_dependencies_caches_and_denied_folders(spaces):
    rels = {h.rel for h in search_spaces("unpaid invoices", spaces=spaces).hits}
    assert rels == {"docs/invoices.md", ".navig/plans/NOW.md"}


def test_inflected_russian_words_meet(spaces):
    assert search_spaces("анализов крови", spaces=spaces).hits[0].rel == "health/ops/blood.md"


def test_a_word_does_not_match_inside_another(spaces):
    assert not search_spaces("voices", spaces=spaces).hits


def test_private_matches_are_withheld_and_counted(spaces):
    found = search_spaces("ferritin", spaces=spaces, include_private=False)
    assert (found.hits, found.withheld) == ([], 1)


def test_running_out_of_time_is_reported(spaces):
    assert not search_spaces("invoice", spaces=spaces, budget_s=-1).complete


@pytest.mark.parametrize("on", [False, True])
def test_agent_source_respects_the_private_switch(spaces, monkeypatch, on):
    from navig.agent.conv import sources
    from navig.agent.tools import search_all_tool as sa

    monkeypatch.setattr(engine, "own_spaces", lambda: spaces)
    monkeypatch.setattr(sources, "_cfg_get", lambda key, default: on if key.endswith("private_spaces") else default)
    rows, status = asyncio.run(sa._spaces("ferritin", 5))
    assert bool(rows) is on
    assert ("withheld" in status) is not on
    if on:
        assert rows[0]["source"] == "space:human" and rows[0]["ref"].endswith("blood.md:3")


def test_a_link_shares_a_private_folder_only_when_it_names_it(spaces):
    def rels(*include):
        return {i.rel for i in lc.collect_candidates("human", spaces["human"], include=include)}

    assert rels() == {"docs/plan.md"}
    assert rels("**") == {"docs/plan.md"}
    assert rels("health/ops/**") == {"health/ops/blood.md"}


def test_edits_and_deletions_are_seen_at_once(spaces):
    doc = spaces["human"] / "docs" / "plan.md"
    assert search_spaces("shoes", spaces=spaces).hits
    doc.write_text("# Plan\n\nBuy a much bigger bicycle.\n", encoding="utf-8")
    assert not search_spaces("shoes", spaces=spaces).hits
    assert search_spaces("bicycle", spaces=spaces).hits
    doc.unlink()
    assert not search_spaces("bicycle", spaces=spaces).hits


def test_a_damaged_index_is_rebuilt(spaces, tmp_path):
    index = tmp_path / "index.db"
    index.write_bytes(b"not a database at all" * 200)
    assert search_spaces("shoes", spaces=spaces, index=index).hits


def test_projects_are_searched_only_on_request(spaces, monkeypatch):
    rows = [{"id": "human", "path": "h", "source": "root"}, {"id": "app", "path": "a", "source": "external"}]
    monkeypatch.setattr("navig.spaces.registry.load_registry", lambda: {"spaces": rows})
    assert set(engine.own_spaces()) == {"human"}
    assert set(engine.own_spaces(projects=True)) == {"human", "app"}


def test_a_disabled_space_is_searched_only_by_name(spaces, monkeypatch):
    from typer.testing import CliRunner

    from navig.commands.space import space_app

    rows = [
        {"id": sid, "path": str(root), "source": "root", "enabled": sid != "company"} for sid, root in spaces.items()
    ]
    monkeypatch.setattr("navig.spaces.registry.load_registry", lambda: {"spaces": rows})
    assert not search_spaces("unpaid invoices").hits
    named = CliRunner().invoke(space_app, ["search", "unpaid", "invoices", "--space", "company", "--json"])
    assert named.exit_code == 0 and "docs/invoices.md" in named.stdout


def test_a_missing_folder_is_reported_and_its_old_text_is_not_served(spaces, monkeypatch):
    from navig.agent.tools import search_all_tool as sa

    assert search_spaces("unpaid invoices", spaces=spaces).hits
    spaces["company"].rename(spaces["company"].with_name("unplugged"))
    found = search_spaces("unpaid invoices", spaces=spaces)
    assert (found.hits, found.complete, found.unavailable) == ([], False, ["company"])
    monkeypatch.setattr(engine, "own_spaces", lambda: spaces)
    assert "company" in asyncio.run(sa._spaces("shoes", 5))[1]


def test_accents_do_not_hide_a_match(spaces):
    doc = spaces["human"] / "docs" / "notes-fr.md"
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text("# Délai\n\nDroit de rétractation: quatorze jours.\n", encoding="utf-8")
    for query in ("retractation", "RÉTRACTATION"):
        hit = search_spaces(query, spaces=spaces).hits[0]
        assert hit.rel == "docs/notes-fr.md" and hit.line == 3
