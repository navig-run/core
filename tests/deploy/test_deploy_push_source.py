"""The folder a deploy pushes, and the commit it records, are the project's own.

`push.source.lstrip("./")` strips characters: `.next` became `next`, `../site` became
`site`. The result goes to `rsync --delete`, so a wrong folder replaces the live site.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from navig.deploy.engine import DeployEngine
from navig.deploy.models import DeployConfig, PushConfig


def _engine(project: Path, source: str = "./dist/") -> DeployEngine:
    cfg = DeployConfig()
    cfg.push = PushConfig(source=source, target="/var/www/app/")
    return DeployEngine(
        config=cfg, server_config={"host": "h", "user": "u"}, remote_ops=MagicMock(),
        cache_dir=project, project_root=project,
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("./dist/", "app/dist"),
        ("dist", "app/dist"),
        (".next", "app/.next"),
        ("./.output/public", "app/.output/public"),
        ("../site/dist", "site/dist"),
        (".", "app"),
        ("./", "app"),
        ("/", "app"),  # never the root of the disk
        ("/dist", "app/dist"),
    ],
)
def test_the_pushed_folder_is_the_one_written_in_the_config(
    tmp_path: Path, source: str, expected: str
) -> None:
    project = tmp_path / "app"
    project.mkdir()
    got = PushConfig(source=source, target="/srv").local_path(project)
    assert got.resolve() == (tmp_path / expected).resolve()


def test_a_dotted_build_folder_reaches_rsync_even_beside_its_undotted_twin(tmp_path: Path) -> None:
    (tmp_path / ".next").mkdir()
    (tmp_path / "next").mkdir()
    messages: list[str] = []
    _engine(tmp_path, ".next")._phase_push(lambda _p, _s, msg: messages.append(msg), dry_run=True)
    assert any(f"rsync {tmp_path / '.next'} " in m for m in messages), messages


def test_the_recorded_commit_is_the_projects_not_the_current_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def repo(name: str) -> tuple[Path, str]:
        path = tmp_path / name
        path.mkdir()
        git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", name], check=True)
        head = subprocess.run(
            [*git, "rev-parse", "--short", "HEAD"], check=True, capture_output=True, text=True
        )
        return path, head.stdout.strip()

    project, project_head = repo("project")
    space, space_head = repo("space")
    assert project_head != space_head
    monkeypatch.chdir(space)  # what navig does before a command runs
    assert _engine(project)._get_git_ref() == project_head


def test_deploy_uses_the_project_the_operator_stands_in_not_the_active_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from navig.commands import deploy

    space, project, outside = (tmp_path / n for n in ("space", "project", "outside"))
    for path in (space / ".navig", project / ".navig", project / "src", outside):
        path.mkdir(parents=True)
    monkeypatch.chdir(space)
    cm = SimpleNamespace(app_config_dir=space / ".navig")

    monkeypatch.setenv("NAVIG_INVOCATION_CWD", str(project / "src"))
    assert deploy._detect_project_root(cm) == project
    # Standing in no project at all: the active space is still the answer.
    monkeypatch.setattr("navig.platform.paths.find_app_root", lambda start: None)
    assert deploy._detect_project_root(cm) == space
