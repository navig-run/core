"""A registry space's `validate` script must pass on the folder as shipped (labs#923)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from navig.commands.space import space_app
from navig.spaces.published import diagnose_published

SPACES = Path(__file__).resolve().parents[3] / "registry" / "spaces"
FOLDERS = sorted(p for p in SPACES.iterdir() if (p / ".navig").is_dir())


def _failed(diag: dict) -> list[tuple[str, str]]:
    return [(c["label"], c["detail"]) for g in diag["groups"] for c in g["checks"] if c["status"] != "ok"]


def test_scan_reaches_the_registry():
    assert len(FOLDERS) >= 40


@pytest.mark.parametrize("folder", FOLDERS, ids=lambda p: p.name)
def test_every_registry_space_ships_what_it_lists(folder):
    assert _failed(diagnose_published(folder, folder.name)) == []


def test_no_registry_space_validates_against_the_working_scaffold():
    stale = []
    for pkg in SPACES.glob("*/package.json"):
        for key, cmd in (json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}).items():
            if "navig space doctor" in cmd and "--published" not in cmd:
                stale.append(f"{pkg.parent.name}:{key}")
    assert stale == []


@pytest.fixture
def space(tmp_path):
    (tmp_path / ".navig" / "skills").mkdir(parents=True)
    (tmp_path / ".navig" / "skills" / "real.yaml").write_text("id: real\n", encoding="utf-8")
    (tmp_path / ".navig" / "space.json").write_text(
        json.dumps({"id": "x", "name": "X", "version": "1.0.0", "skills": ["real"]}), encoding="utf-8")
    for doc in ("README.md", "LICENSE"):
        (tmp_path / doc).write_text("x", encoding="utf-8")
    return tmp_path


def test_cli_passes_then_fails_on_a_skill_that_is_not_shipped(space):
    args = ["doctor", str(space), "--published"]
    assert CliRunner().invoke(space_app, args).exit_code == 0
    manifest = space / ".navig" / "space.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    manifest.write_text(json.dumps(data | {"skills": ["real", "ghost"]}), encoding="utf-8")
    result = CliRunner().invoke(space_app, args)
    assert result.exit_code == 1
    assert "ghost" in result.output


@pytest.mark.parametrize("text", ["{", "[]", None])
def test_a_broken_or_missing_manifest_is_reported_not_raised(space, text):
    manifest = space / ".navig" / "space.json"
    manifest.unlink() if text is None else manifest.write_text(text, encoding="utf-8")
    assert _failed(diagnose_published(space, "x"))[0][0] == ".navig/space.json"


def test_published_refuses_to_write(space):
    before = sorted(space.rglob("*"))
    assert CliRunner().invoke(space_app, ["doctor", str(space), "--published", "--fix"]).exit_code == 2
    assert sorted(space.rglob("*")) == before
