"""`navig install` remembers where an asset came from, so freeze, update and remove work.

Measured 2026-12-20: an install left no trace of its source. `install freeze` had nothing
to print (it was a stub), `install update` did nothing without the full spec typed again,
and `install remove` knew two of the seven kinds `install add` writes — a block or persona
could be installed and listed, but not removed. A removed Space also stayed in the spaces
registry, pointing at a folder that was gone.

The record is `store/installed.json`. The commit comes from the GitHub archive itself (the
pax global header), so a frozen spec reinstalls the exact tree that is on disk.
"""

from __future__ import annotations

import io
import json
import tarfile

import pytest
from typer.testing import CliRunner

import navig.commands.install as install

runner = CliRunner()

SHA = "0123456789abcdef0123456789abcdef01234567"
SHA2 = "89abcdef0123456789abcdef0123456789abcdef"


@pytest.fixture
def store(tmp_path, monkeypatch):
    """An empty user store under tmp_path, with every install root inside it."""
    import navig.platform.paths as paths

    roots = {
        "skill": tmp_path / "store" / "skills",
        "space": tmp_path / "spaces",
        "block": tmp_path / "store" / "blocks",
        "persona": tmp_path / "config" / "personas",
        "formation": tmp_path / "store" / "formations",
        "prompt": tmp_path / "store" / "prompts",
        "webapp": tmp_path / "config" / "webapps",
    }
    monkeypatch.setattr(paths, "store_dir", lambda: tmp_path / "store")
    monkeypatch.setattr(paths, "spaces_dir", lambda: roots["space"])
    monkeypatch.setattr(paths, "config_dir", lambda: tmp_path / "config")
    return roots


@pytest.fixture
def downloads(monkeypatch):
    """Replace the network: every download writes a small asset and reports a commit."""
    calls: list[dict] = []
    state = {"commit": SHA, "fail": set()}

    def fake(owner, repo, ref, subpath, dest, force, *, additive=False,
             capabilities_only=False, meta=None):
        calls.append({"owner": owner, "repo": repo, "ref": ref, "subpath": list(subpath),
                      "dest": dest, "force": force})
        if dest.name in state["fail"]:
            raise ValueError("boom")
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "SKILL.md").write_text(f"---\nname: {dest.name}\n---\nbody", encoding="utf-8")
        if meta is not None:
            meta["commit"] = state["commit"]
        return {"added": 1, "refreshed": 0, "preserved": 0} if additive else None

    monkeypatch.setattr(install, "_download_subtree", fake)
    # Spaces register themselves; keep the real registry out of a unit test.
    import navig.spaces.registry as registry

    monkeypatch.setattr(registry, "register", lambda *a, **k: None)
    fake.calls = calls
    fake.state = state
    return fake


def _records(store) -> dict:
    target = store["skill"].parent / "installed.json"
    return json.loads(target.read_text(encoding="utf-8"))["assets"] if target.exists() else {}


# ── the commit comes from the archive ────────────────────────────────────────


def _archive(comment: str | None) -> bytes:
    buf = io.BytesIO()
    headers = {"comment": comment} if comment is not None else {}
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.PAX_FORMAT, pax_headers=headers) as tar:
        data = b"---\nname: demo\n---\n"
        member = tarfile.TarInfo("repo-main/skills/demo/SKILL.md")
        member.size = len(data)
        tar.addfile(member, io.BytesIO(data))
    return buf.getvalue()


@pytest.mark.parametrize(
    ("comment", "expected"),
    [(SHA, SHA), (None, None), ("not a commit id", None), (SHA.upper(), None)],
)
def test_the_commit_is_read_from_the_archive_header(comment, expected) -> None:
    with tarfile.open(fileobj=io.BytesIO(_archive(comment)), mode="r:gz") as tar:
        assert install._archive_commit(tar) == expected


def test_a_download_reports_the_commit_it_fetched(tmp_path, monkeypatch) -> None:
    """The real download path, with only the HTTP response replaced."""
    monkeypatch.setattr(
        install.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(_archive(SHA))
    )
    meta: dict = {}
    install._download_subtree(
        "owner", "repo", "main", ["skills", "demo"], tmp_path / "demo", False, meta=meta
    )
    assert meta == {"commit": SHA}
    assert (tmp_path / "demo" / "SKILL.md").is_file()


# ── install records its source ───────────────────────────────────────────────


def test_install_records_source_ref_and_commit(store, downloads) -> None:
    install.install_asset("skill:navig-run/registry/cli-skills/developer/git-ops")
    record = _records(store)["skill/git-ops"]
    assert record["source"] == "navig-run/registry/cli-skills/developer/git-ops"
    assert record["ref"] == "main"
    assert record["commit"] == SHA
    assert record["installed_at"] == record["updated_at"]


def test_a_reinstall_keeps_the_first_install_date_and_takes_the_new_commit(
    store, downloads, monkeypatch
) -> None:
    install.install_asset("skill:owner/repo/skills/demo")
    first = _records(store)["skill/demo"]
    downloads.state["commit"] = SHA2
    install.install_asset("skill:owner/repo/skills/demo", force=True)
    second = _records(store)["skill/demo"]
    assert second["installed_at"] == first["installed_at"]
    assert second["commit"] == SHA2


def test_the_fallback_branch_that_worked_is_the_one_recorded(store, downloads, monkeypatch) -> None:
    """`main` 404s and `master` works: an update must ask for `master` next time."""
    real = install._download_subtree

    def main_is_missing(owner, repo, ref, *a, **k):
        if ref == "main":
            raise install.urllib.error.HTTPError("u", 404, "not found", {}, None)
        return real(owner, repo, ref, *a, **k)

    monkeypatch.setattr(install, "_download_subtree", main_is_missing)
    install.install_asset("skill:owner/repo/skills/demo")
    assert _records(store)["skill/demo"]["ref"] == "master"


def test_a_record_that_cannot_be_written_does_not_fail_the_install(
    store, downloads, monkeypatch, capsys
) -> None:
    import navig.core.json_io as json_io

    def refuse(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(json_io, "atomic_write_json", refuse)
    install.install_asset("skill:owner/repo/skills/demo")
    assert (store["skill"] / "demo" / "SKILL.md").is_file()
    assert "could not be recorded" in capsys.readouterr().out


def test_a_project_local_install_is_not_recorded(store, downloads, tmp_path) -> None:
    install.install_asset("skill:owner/repo/skills/demo", install_root=tmp_path / "proj" / "skills")
    assert (tmp_path / "proj" / "skills" / "demo").is_dir()
    assert _records(store) == {}


def test_a_persona_spec_installs_as_a_persona(store, downloads) -> None:
    """`persona:` was not a known prefix, so the persona landed in the skills store."""
    assert install._parse_spec("persona:owner/repo")["type"] == "persona"
    install.install_asset("persona:owner/repo/voices/calm")
    assert (store["persona"] / "calm").is_dir()
    assert not (store["skill"] / "calm").exists()


@pytest.mark.parametrize(
    "spec",
    [
        "skill:navig-run/registry/cli-skills/developer/git-ops",
        "space:myorg/ops-space@v1.2.0",
        "block:owner/repo/blocks/db-snapshot",
        "persona:owner/repo/voices/calm",
        "formation:owner/repo",
    ],
)
def test_a_recorded_spec_parses_back_to_the_same_asset(store, downloads, spec) -> None:
    install.install_asset(spec)
    asked = install._parse_spec(spec)
    record = next(iter(_records(store).values()))
    again = install._parse_spec(install._spec_of(record))
    assert again == asked
    pinned = install._parse_spec(install._spec_of(record, pinned=True))
    assert {**pinned, "ref": asked["ref"]} == asked
    assert pinned["ref"] == SHA


# ── freeze ───────────────────────────────────────────────────────────────────


def test_freeze_prints_a_spec_pinned_to_the_commit(store, downloads) -> None:
    install.install_asset("skill:owner/repo/skills/demo")
    (store["skill"] / "by-hand").mkdir()
    result = runner.invoke(install.install_app, ["freeze"])
    assert result.exit_code == 0, result.output
    lines = result.output.strip().splitlines()
    assert lines[0].startswith("# skill by-hand: no source recorded")
    assert lines[1] == f"skill:owner/repo/skills/demo@{SHA}"


def test_freeze_says_when_a_spec_is_not_pinned(store, downloads) -> None:
    downloads.state["commit"] = None
    install.install_asset("skill:owner/repo/skills/demo@v2")
    lines = runner.invoke(install.install_app, ["freeze"]).output.strip().splitlines()
    assert lines == [
        "# skill demo: commit unknown, the next line follows its branch or tag",
        "skill:owner/repo/skills/demo@v2",
    ]


def test_freeze_json_carries_the_same_rows(store, downloads) -> None:
    install.install_asset("skill:owner/repo/skills/demo")
    result = runner.invoke(install.install_app, ["freeze", "--json"])
    assert json.loads(result.output) == {
        "assets": [
            {"type": "skill", "name": "demo", "spec": f"skill:owner/repo/skills/demo@{SHA}",
             "pinned": True}
        ]
    }


def test_a_lock_file_restores_what_freeze_printed(store, downloads, tmp_path) -> None:
    """freeze → add --from → freeze is stable: the lock file round-trips."""
    install.install_asset("skill:owner/repo/skills/demo")
    install.install_asset("space:myorg/ops-space")
    frozen = runner.invoke(install.install_app, ["freeze"]).output
    lock = tmp_path / "navig.lock"
    lock.write_text(frozen, encoding="utf-8")

    for kind, name in (("skill", "demo"), ("space", "ops-space")):
        assert runner.invoke(install.install_app, ["remove", f"{kind}:{name}", "--force"]).exit_code == 0
    assert runner.invoke(install.install_app, ["freeze"]).output.strip() == ""

    downloads.calls.clear()
    restored = runner.invoke(install.install_app, ["add", "--from", str(lock)])
    assert restored.exit_code == 0, restored.output
    assert [c["ref"] for c in downloads.calls] == [SHA, SHA]
    assert runner.invoke(install.install_app, ["freeze"]).output == frozen


def test_a_lock_file_with_a_spec_that_fails_exits_nonzero(store, downloads, tmp_path) -> None:
    lock = tmp_path / "navig.lock"
    lock.write_text("# a comment\nskill:owner/repo/skills/demo\nskill:owner/repo/skills/broken\n",
                    encoding="utf-8")
    downloads.state["fail"].add("broken")
    result = runner.invoke(install.install_app, ["add", "--from", str(lock)])
    assert result.exit_code == 1
    assert "1 of 2 installed" in result.output
    assert (store["skill"] / "demo").is_dir()


@pytest.mark.parametrize("argv", [["add"], ["add", "skill:a/b", "--from", "x.lock"]])
def test_add_needs_exactly_one_of_a_spec_and_a_file(store, downloads, argv) -> None:
    assert runner.invoke(install.install_app, argv).exit_code == 1
    assert downloads.calls == []


def test_an_empty_or_missing_lock_file_is_an_error(store, downloads, tmp_path) -> None:
    empty = tmp_path / "empty.lock"
    empty.write_text("# nothing here\n", encoding="utf-8")
    assert runner.invoke(install.install_app, ["add", "--from", str(empty)]).exit_code == 1
    assert runner.invoke(install.install_app, ["add", "--from", str(tmp_path / "no.lock")]).exit_code == 1


# ── update by name, and all ──────────────────────────────────────────────────


def test_update_by_name_reinstalls_from_the_recorded_source(store, downloads) -> None:
    install.install_asset("skill:owner/repo/skills/demo@v2")
    downloads.calls.clear()
    result = runner.invoke(install.install_app, ["update", "demo"])
    assert result.exit_code == 0, result.output
    assert [(c["owner"], c["repo"], c["subpath"], c["ref"], c["force"]) for c in downloads.calls] == [
        ("owner", "repo", ["skills", "demo"], "v2", True)
    ]


def test_update_by_name_without_a_recorded_source_says_what_to_do(store, downloads) -> None:
    (store["skill"] / "by-hand").mkdir(parents=True)
    result = runner.invoke(install.install_app, ["update", "by-hand"])
    assert result.exit_code == 1
    assert "No source is recorded" in result.output
    # The hint once held `[/path]`, which Rich takes for a closing tag and raises on.
    assert "navig install update <type>:<owner>/<repo>/<path>" in result.output
    assert downloads.calls == []


def test_update_of_something_not_installed_exits_nonzero(store, downloads) -> None:
    result = runner.invoke(install.install_app, ["update", "ghost"])
    assert result.exit_code == 1
    assert "not installed" in result.output


def test_update_all_updates_every_recorded_asset_and_counts_the_rest(store, downloads) -> None:
    install.install_asset("skill:owner/repo/skills/demo")
    install.install_asset("space:myorg/ops-space")
    (store["skill"] / "by-hand").mkdir()
    downloads.calls.clear()
    result = runner.invoke(install.install_app, ["update", "--all"])
    assert result.exit_code == 0, result.output
    assert sorted(c["dest"].name for c in downloads.calls) == ["demo", "ops-space"]
    assert "2 of 2 updated" in result.output
    assert "1 skipped (no recorded source)" in result.output


def test_update_all_exits_nonzero_when_one_fails_and_still_does_the_rest(store, downloads) -> None:
    install.install_asset("skill:owner/repo/skills/alpha")
    install.install_asset("skill:owner/repo/skills/beta")
    downloads.state["fail"].add("alpha")
    downloads.calls.clear()
    result = runner.invoke(install.install_app, ["update", "--all"])
    assert result.exit_code == 1
    assert "1 of 2 updated" in result.output
    assert [c["dest"].name for c in downloads.calls] == ["alpha", "beta"]


def test_update_all_with_nothing_recorded_is_an_error_not_a_silent_success(store, downloads) -> None:
    (store["skill"] / "by-hand").mkdir(parents=True)
    result = runner.invoke(install.install_app, ["update", "--all"])
    assert result.exit_code == 1
    assert "navig install update <type>:<owner>/<repo>/<path>" in result.output


def test_upgrade_by_name_refreshes_capabilities_from_the_recorded_source(
    store, downloads, monkeypatch
) -> None:
    install.install_asset("space:myorg/ops-space@v1")
    seen: list[tuple] = []
    monkeypatch.setattr(
        install, "install_asset", lambda spec, **k: seen.append((spec, k.get("upgrade")))
    )
    assert runner.invoke(install.install_app, ["upgrade", "ops-space"]).exit_code == 0
    assert seen == [("space:myorg/ops-space@v1", True)]


# ── remove covers every kind ─────────────────────────────────────────────────


@pytest.mark.parametrize("kind", ["skill", "space", "block", "persona", "formation", "prompt", "webapp"])
def test_remove_deletes_any_kind_and_drops_its_record(store, downloads, monkeypatch, kind) -> None:
    import navig.spaces.registry as registry

    forgotten: list[tuple] = []
    monkeypatch.setattr(
        registry, "forget", lambda path, **k: forgotten.append((path, k)) or True
    )
    install.install_asset(f"{kind}:owner/repo/things/demo")
    dest = store[kind] / "demo"
    assert dest.is_dir() and f"{kind}/demo" in _records(store)

    result = runner.invoke(install.install_app, ["remove", "demo", "--force"])
    assert result.exit_code == 0, result.output
    assert not dest.exists()
    assert _records(store) == {}
    # A removed Space leaves the registry too; no other kind touches it.
    assert forgotten == ([(str(dest), {"remember": False})] if kind == "space" else [])


def test_a_name_two_kinds_share_is_refused_until_the_kind_is_given(store, downloads) -> None:
    install.install_asset("skill:owner/repo/skills/demo")
    install.install_asset("block:owner/repo/blocks/demo")
    refused = runner.invoke(install.install_app, ["remove", "demo", "--force"])
    assert refused.exit_code == 1
    assert "skill:demo" in refused.output
    assert (store["skill"] / "demo").is_dir() and (store["block"] / "demo").is_dir()

    assert runner.invoke(install.install_app, ["remove", "block:demo", "--force"]).exit_code == 0
    assert (store["skill"] / "demo").is_dir()
    assert not (store["block"] / "demo").exists()
    assert list(_records(store)) == ["skill/demo"]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("ops", (None, "ops")),
        ("space:ops", ("space", "ops")),
        ("space/ops", ("space", "ops")),
        ("skill:owner/repo/skills/git-ops@v2", ("skill", "git-ops")),
        ("github:owner/repo/skills/git-ops", (None, "git-ops")),
        ("owner/repo", (None, "repo")),
    ],
)
def test_a_spec_names_a_kind_only_when_it_says_one(store, spec, expected) -> None:
    assert install._split_kind(spec) == expected


def test_show_prints_the_recorded_source(store, downloads) -> None:
    install.install_asset("skill:owner/repo/skills/demo")
    (store["skill"] / "by-hand").mkdir()
    (store["skill"] / "by-hand" / "SKILL.md").write_text("x", encoding="utf-8")
    shown = runner.invoke(install.install_app, ["show", "demo"]).output
    assert "owner/repo/skills/demo@main" in shown
    assert SHA[:12] in shown
    assert "not recorded" in runner.invoke(install.install_app, ["show", "by-hand"]).output


def test_remove_survives_a_registry_that_cannot_be_updated(store, downloads, monkeypatch) -> None:
    import navig.spaces.registry as registry

    def locked(*a, **k):
        raise OSError("registry locked")

    monkeypatch.setattr(registry, "forget", locked)
    install.install_asset("space:myorg/ops-space")
    result = runner.invoke(install.install_app, ["remove", "ops-space", "--force"])
    assert result.exit_code == 0
    assert not (store["space"] / "ops-space").exists()
    assert "navig space forget ops-space" in result.output



def test_a_space_with_a_root_manifest_is_not_reported_as_broken(tmp_path):
    """`.navig/` is one way to be a space; a manifest at the root is the other."""
    space = tmp_path / "ops-space"
    space.mkdir()
    (space / "space.json").write_text('{"id": "ops-space"}', encoding="utf-8")
    assert install._asset_fault("space", space) is None
    (space / "space.json").unlink()
    (space / "notes.txt").write_text("x", encoding="utf-8")
    assert install._asset_fault("space", space)
