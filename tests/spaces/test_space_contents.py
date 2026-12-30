"""`navig space doctor --contents` / `--all`: what is inside a space matches what it says."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig.spaces import contents


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding="utf-8")


def _checks(root: Path, group: str, **kw) -> dict[str, dict]:
    kw.setdefault("known", {"garden"})
    groups = {g["name"]: g["checks"] for g in contents.content_groups(root, **kw)}
    return {c["label"]: c for c in groups.get(group, [])}


def test_an_empty_folder_has_nothing_to_report(tmp_path):
    assert contents.content_groups(tmp_path, known=set()) == []


def test_ids_that_disagree_with_the_registry_are_broken(tmp_path):
    _write(tmp_path / ".navig/space.json", {"space_id": "garden"})
    _write(tmp_path / "NAVIG.md", "---\nspace: gardn\n---\n# Garden\n")
    row = _checks(tmp_path, "Identity", registry_id="garden")["space id"]
    assert row["status"] == "missing"
    assert "NAVIG.md space says 'gardn'" in row["detail"]
    _write(tmp_path / "NAVIG.md", "---\nspace: garden\n---\n")
    assert _checks(tmp_path, "Identity", registry_id="garden")["space id"]["status"] == "ok"


def test_a_workspace_id_is_not_a_wrong_space_id(tmp_path):
    _write(tmp_path / "config.json", {"id": "ws_123"})
    assert "space id" not in _checks(tmp_path, "Identity")


def test_a_damaged_manifest_is_reported_not_raised(tmp_path):
    _write(tmp_path / ".navig/space.json", "{oops")
    _write(tmp_path / "config.json", [1])
    rows = _checks(tmp_path, "Identity")
    assert rows[".navig/space.json"]["status"] == "missing"
    assert rows["config.json"]["detail"] == "is not a JSON object"


def test_record_files_a_bare_list_included(tmp_path):
    full = {"id": "1", "created_at": "2026-01-01", "source": "me"}
    _write(tmp_path / "data/list.json", [full])  # the old script crashed on this one
    _write(tmp_path / "data/keyed.json", {"items": [full, {"id": "2"}]})
    _write(tmp_path / "data/none.json", {"a": 1})
    _write(tmp_path / "data/bad.json", "{")
    status = {k: v["status"] for k, v in _checks(tmp_path, "Records").items()}
    assert status == {
        "data/list.json": "ok", "data/keyed.json": "warn",
        "data/none.json": "warn", "data/bad.json": "missing",
    }


def test_an_archived_file_that_vanished_is_broken(tmp_path):
    box = tmp_path / "archive/records/backup"
    _write(box / "SHA256SUMS", "# list\nabc  kept.tar\ndef *gone file.tar\n")
    _write(box / "kept.tar", "x")
    row = _checks(tmp_path, "Records")["archive/records/backup"]
    assert row["status"] == "missing"
    assert row["detail"] == "1 of 2 archived files are gone: gone file.tar"


def test_declared_capabilities_must_be_in_their_own_folder(tmp_path):
    _write(tmp_path / ".navig/space.json", {
        "agents": ["scout"], "skills": [{"id": "dig"}, "plant"], "formations": ["crew"],
    })
    _write(tmp_path / ".navig/agents/scout.md", "x")
    _write(tmp_path / ".navig/skills/dig/SKILL.md", "x")
    _write(tmp_path / ".navig/refs/notes/plant.md", "a note, not a skill")
    _write(tmp_path / "docs/formations.md", "The `crew` formation.")
    rows = _checks(tmp_path, "Capabilities")
    assert rows["declared agents"]["status"] == "ok"
    assert rows["declared skills"]["detail"] == "not in the space: plant"
    assert rows["declared formations"]["status"] == "warn"


def test_a_link_to_an_unregistered_space_is_a_warning(tmp_path):
    _write(tmp_path / ".navig/space.json", {"relations": {"links": [{"space": "garden"}, {"space": "attic"}]}})
    row = _checks(tmp_path, "Relations")["linked spaces"]
    assert (row["status"], row["detail"]) == ("warn", "not registered here: attic")


@pytest.mark.parametrize("link", [
    "docs/a.md", "docs/a.md#part", "<docs/with space.md>", "docs/with%20space.md",
    'docs/a.md "title"', "docs/a (1).md".replace(" ", ""), "https://example.com/x", "mailto:a@b.c", "#top",
])
def test_links_that_lead_somewhere(tmp_path, link):
    for name in ("a.md", "with space.md", "a(1).md"):
        _write(tmp_path / "docs" / name, "x")
    _write(tmp_path / "README.md", f"[x]({link})")
    assert contents.dead_links(tmp_path / "README.md") == []


def test_dead_links_are_found_and_examples_in_code_are_not(tmp_path):
    _write(tmp_path / "README.md", "[x](gone.md) `[y](example.md)`\n```\n[z](sample.md)\n```\n")
    assert contents.dead_links(tmp_path / "README.md") == ["gone.md"]
    _write(tmp_path / "docs/node_modules/pkg/README.md", "[x](nope.md)")
    assert _checks(tmp_path, "Documents")["links in documents"]["detail"] == "1 lead to nothing"


@pytest.fixture
def registered(tmp_path, monkeypatch):
    good, bad = tmp_path / "garden", tmp_path / "attic"
    _write(good / "README.md", "fine")
    _write(bad / "data/x.json", "{")
    spaces = {"garden": good, "attic": bad, "lost": tmp_path / "lost"}
    monkeypatch.setattr("navig.spaces.relations.registered_spaces", lambda: spaces)
    return spaces


def _run(*args: str):
    from navig.commands.space import space_app

    return CliRunner().invoke(space_app, ["doctor", *args])


def test_all_reports_every_space_and_fails_on_a_broken_one(registered):
    result = _run("--all", "--json")
    assert result.exit_code == 1
    rows = {r["space"]: r for r in json.loads(result.output)}
    assert {k: r["missing"] for k, r in rows.items()} == {"attic": 1, "garden": 0, "lost": 1}
    assert _run("--all").exit_code == 1


def test_all_passes_when_nothing_is_broken(registered):
    del registered["attic"], registered["lost"]
    assert _run("--all").exit_code == 0


def test_all_refuses_to_be_combined_with_a_repair(registered):
    assert _run("--all", "--fix").exit_code == 2


def test_contents_adds_its_findings_and_changes_nothing(registered):
    root = registered["attic"]
    before = sorted(p.relative_to(root) for p in root.rglob("*"))
    plain = json.loads(_run(str(root), "--json").output)
    full = json.loads(_run(str(root), "--contents", "--json").output)
    assert full["missing"] == plain["missing"] + 1
    assert "Records" in {g["name"] for g in full["groups"]}
    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before
    shown = _run(str(root), "--contents").output
    assert "data/x.json" in shown and "content finding(s) by hand" in shown


def test_jsonl_stores_are_read_and_repeated_ids_named(tmp_path):
    from navig.spaces.contents import _records

    data = tmp_path / "data"
    data.mkdir()
    row = '{"id": "a", "created_at": "2026-01-01", "source": "x"}'
    (data / "good.jsonl").write_text(row + "\n\n", encoding="utf-8")
    (data / "twice.jsonl").write_text(f"{row}\n{row}\n", encoding="utf-8")
    (data / "broken.jsonl").write_text(f"{row}\n{{oops\n", encoding="utf-8")
    checks = [(c["status"], c["label"], c["detail"]) for c in _records(tmp_path)]
    assert ("ok", "data/good.jsonl", "1 records") in checks
    assert any(s == "warn" and lab == "data/twice.jsonl" and "more than once: a" in d for s, lab, d in checks)
    assert any(s == "missing" and lab == "data/broken.jsonl" and "line 2" in d for s, lab, d in checks)
