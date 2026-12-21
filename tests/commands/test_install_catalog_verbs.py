"""`navig install` — five verbs were stubs that warned and exited 0.

Measured 2026-12-19: `show`, `freeze`, `status`, `search` and `browse` each printed
"not yet implemented" and returned. `navig install search docker` then added "No assets
found matching 'docker'" (nothing had been searched) and `--json` printed `[]`; all five
exited 0. `search` and `browse` now read the Bay catalog that already ships in the
package; `show` and `status` read what is on disk; `freeze` fails honestly, because an
install records no version to freeze.

Two more faults sat beside them: `install list` named two of the seven kinds
`install add` writes, and `install remove` deleted a whole Space folder without asking —
its `--force` flag promised to skip a confirmation that did not exist.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

import navig.commands.install as install

runner = CliRunner()
TAB = chr(9)

_ITEMS = [
    {
        "slug": "git-ops",
        "kind": "skill",
        "name": "Git Ops",
        "tagline": "Inspect and manage Git repositories on any system",
        "tags": ["developer"],
        "install": "navig skill install github:navig-run/registry/cli-skills/developer/git-ops",
        "installed": False,
    },
    {
        "slug": "system-space",
        "kind": "space",
        "name": "System",
        "tagline": "OS and filesystem operator",
        "tags": ["studio"],
        "install": "navig space install github:navig-run/registry/spaces/system-space",
        "installed": True,
    },
    {
        "slug": "the-navigator",
        "kind": "persona",
        "name": "The Navigator",
        "description": "Organizing intelligence for life and work",
        "install": "navig install add persona:navig-run/registry/personas/the-navigator",
    },
]


@pytest.fixture
def catalog(monkeypatch):
    """A three-item catalog; records the `kind` filter each call asked for."""
    import navig.gateway.deck.routes.catalog as bay

    asked: list[str | None] = []

    def fake(*, kind=None, surface=None):
        asked.append(kind)
        items = [i for i in _ITEMS if not kind or i["kind"] == kind]
        return {"items": items, "count": len(items), "source": "bundled"}

    monkeypatch.setattr(bay, "gather_bay_items", fake)
    return asked


def test_search_finds_an_item_and_prints_how_to_install_it(catalog) -> None:
    result = runner.invoke(install.install_app, ["search", "git"])
    assert result.exit_code == 0, result.output
    assert "git-ops" in result.output
    assert "navig skill install github:navig-run/registry/cli-skills/developer/git-ops" in (
        result.output.replace("\n", "")
    )
    assert "system-space" not in result.output


def test_search_json_is_the_matching_items(catalog) -> None:
    result = runner.invoke(install.install_app, ["search", "filesystem", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert [r["name"] for r in rows] == ["system-space"]
    assert rows[0]["type"] == "space" and rows[0]["installed"] is True
    assert rows[0]["install"].startswith("navig space install ")


def test_every_word_of_the_query_must_match(catalog) -> None:
    assert [a["name"] for a in install.search_assets("git repositories")] == ["git-ops"]
    assert install.search_assets("git filesystem") == []


def test_a_query_word_matches_the_start_of_a_word_not_any_substring(catalog) -> None:
    """`git` matched "digital" in the real catalog: a substring is not a hit."""
    assert install.search_assets("sit") == []  # inside "repoSITories"
    assert [a["name"] for a in install.search_assets("repo")] == ["git-ops"]


def test_a_name_match_comes_before_a_description_match(catalog) -> None:
    """`system` is in the first item's description and in the second item's name."""
    assert [a["name"] for a in install.search_assets("system")] == ["system-space", "git-ops"]


def test_a_search_with_no_match_says_so_and_is_not_an_error(catalog) -> None:
    result = runner.invoke(install.install_app, ["search", "kubernetes"])
    assert result.exit_code == 0, result.output
    assert "Nothing in the catalog matches" in result.output


def test_browse_lists_everything_and_passes_the_type_filter(catalog) -> None:
    everything = runner.invoke(install.install_app, ["browse", "--plain"])
    assert everything.exit_code == 0, everything.output
    assert [line.split("\t")[1] for line in everything.output.strip().splitlines()] == [
        "git-ops",
        "system-space",
        "the-navigator",
    ]
    only = runner.invoke(install.install_app, ["browse", "--type", "space", "--json"])
    assert [r["name"] for r in json.loads(only.output)] == ["system-space"]
    assert catalog == [None, "space"]


def test_an_item_of_unknown_install_state_is_not_reported_as_absent(catalog) -> None:
    """The persona carries no `installed` flag: unknown must not render as "not installed"."""
    rows = {a["name"]: a for a in install.browse_assets()}
    assert rows["the-navigator"]["installed"] is None
    assert install._installed_cell(rows["the-navigator"]) != install._installed_cell(
        rows["git-ops"]
    )


@pytest.mark.parametrize("argv", [["search", "git"], ["search", "git", "--json"], ["browse"]])
def test_an_install_without_a_catalog_fails_instead_of_reporting_nothing(monkeypatch, argv) -> None:
    """An empty result here would read as "no such asset exists"."""
    import navig.gateway.deck.routes.catalog as bay

    monkeypatch.setattr(
        bay, "gather_bay_items", lambda **_k: {"items": [], "count": 0, "source": "unavailable"}
    )
    result = runner.invoke(install.install_app, argv)
    assert result.exit_code == 1
    assert "[]" not in result.output


def test_freeze_does_nothing_yet_and_says_so() -> None:
    result = runner.invoke(install.install_app, ["freeze"])
    assert result.exit_code == 1
    assert "not available yet" in result.output


def test_help_lists_the_verbs_that_work_and_not_the_one_that_does_not() -> None:
    result = runner.invoke(install.install_app, ["--help"])
    assert result.exit_code == 0
    listed = [line.split()[1] for line in result.output.splitlines() if line.startswith("│ ")]
    assert {"search", "browse", "list", "show", "status"} <= set(listed)
    assert "freeze" not in listed


# ── what is installed: list, show, status, remove ────────────────────────────


@pytest.fixture
def store(tmp_path, monkeypatch):
    """A store with a good skill, a broken skill, a space and a block."""
    roots = {
        "skill": tmp_path / "store" / "skills",
        "space": tmp_path / "spaces",
        "block": tmp_path / "store" / "blocks",
        "persona": tmp_path / "personas",
    }
    (roots["skill"] / "git-ops").mkdir(parents=True)
    (roots["skill"] / "git-ops" / "SKILL.md").write_text("# git-ops", encoding="utf-8")
    (roots["skill"] / "half-copied").mkdir()
    (roots["skill"] / "half-copied" / "evals.json").write_text("{}", encoding="utf-8")
    (roots["space"] / "home-space" / ".navig" / "memory").mkdir(parents=True)
    (roots["space"] / "home-space" / ".navig" / "memory" / "notes.md").write_text(
        "kept", encoding="utf-8"
    )
    (roots["block"] / "db-snapshot").mkdir(parents=True)
    (roots["block"] / "db-snapshot" / "block.yaml").write_text("id: db-snapshot", encoding="utf-8")
    monkeypatch.setattr(install, "_install_roots", lambda: list(roots.items()))

    import navig.platform.paths as paths

    monkeypatch.setattr(paths, "store_dir", lambda: tmp_path / "store")
    monkeypatch.setattr(paths, "spaces_dir", lambda: roots["space"])
    return roots


def test_list_shows_every_kind_install_add_writes(store) -> None:
    """A block installed with `install add block:…` was missing from the list."""
    result = runner.invoke(install.install_app, ["list", "--plain"])
    assert result.exit_code == 0, result.output
    rows = [line.split(TAB)[:2] for line in result.output.strip().splitlines()]
    assert rows == [
        ["skill", "git-ops"],
        ["skill", "half-copied"],
        ["space", "home-space"],
        ["block", "db-snapshot"],
    ]


def test_the_roots_cover_every_destination_install_add_can_choose() -> None:
    """`_install_roots` is the read side of `_dest_for`: a kind added to one must reach the other."""
    listed = dict(install._install_roots())
    for typ in ("skill", "space", "block", "persona", "formation", "prompt", "webapp"):
        assert install._dest_for(typ, "x").parent == listed[typ], typ


def test_show_reports_an_installed_asset(store) -> None:
    result = runner.invoke(install.install_app, ["show", "skill:someone/git-ops"])
    assert result.exit_code == 0, result.output
    assert "git-ops" in result.output and "skill" in result.output and "ok" in result.output


def test_show_of_something_not_installed_exits_nonzero(store) -> None:
    result = runner.invoke(install.install_app, ["show", "nope"])
    assert result.exit_code == 1
    assert "not installed" in result.output


def test_status_names_the_asset_that_cannot_load_and_exits_nonzero(store) -> None:
    result = runner.invoke(install.install_app, ["status", "--json"])
    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert {a["name"]: a["fault"] for a in payload["assets"]} == {
        "git-ops": None,
        "half-copied": "SKILL.md is missing",
        "home-space": None,
        "db-snapshot": None,
    }


def test_status_is_clean_when_everything_is_present(store) -> None:
    (store["skill"] / "half-copied" / "SKILL.md").write_text("# fixed", encoding="utf-8")
    result = runner.invoke(install.install_app, ["status"])
    assert result.exit_code == 0, result.output
    assert "all present" in result.output


def test_remove_asks_first_and_a_refusal_deletes_nothing(store, monkeypatch) -> None:
    """It used to delete the Space — memory, plans, inbox — without a question."""
    asked: list[dict] = []

    def refuse(**kwargs):
        asked.append(kwargs)
        return False

    monkeypatch.setattr(install.ch, "confirm_operation", refuse)
    result = runner.invoke(install.install_app, ["remove", "home-space"])
    assert result.exit_code == 1
    assert asked and asked[0]["operation_type"] == "critical" and asked[0]["auto_confirm"] is False
    assert (store["space"] / "home-space" / ".navig" / "memory" / "notes.md").exists()


def test_remove_force_skips_the_question_and_deletes(store, monkeypatch) -> None:
    seen: list[bool] = []
    monkeypatch.setattr(
        install.ch,
        "confirm_operation",
        lambda **kwargs: seen.append(kwargs["auto_confirm"]) or kwargs["auto_confirm"],
    )
    result = runner.invoke(install.install_app, ["remove", "git-ops", "--force"])
    assert result.exit_code == 0, result.output
    assert seen == [True]
    assert not (store["skill"] / "git-ops").exists()


@pytest.mark.parametrize("verb", ["update", "upgrade"])
def test_update_without_a_spec_did_nothing_and_says_so(verb) -> None:
    result = runner.invoke(install.install_app, [verb])
    assert result.exit_code == 1


def test_the_catalog_that_ships_in_the_package_is_searchable() -> None:
    """Not a mock: the bundled `navig/data/bay-catalog.json` through the real reader."""
    assets = install.browse_assets()
    assert len(assets) > 20
    assert all(a["type"] != "?" and a["name"] != "?" for a in assets)
    assert any(a["install"] for a in assets)
