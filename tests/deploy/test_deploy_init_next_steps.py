"""`navig deploy init` must point at the app deploy flow, not the NAVIG host installer.

`navig host deploy` installs/starts NAVIG itself on a host over SSH; the app deploy this
command scaffolds runs through `navig deploy run`. Review: labs#160 (F0151).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

import navig.commands.deploy as deploy_mod


def test_deploy_init_next_steps_name_deploy_run(tmp_path) -> None:
    cm = MagicMock()
    cm.get_active_host.return_value = "prod"
    cm.get_active_app.return_value = "site"
    with (
        patch("navig.config.get_config_manager", return_value=cm),
        patch.object(deploy_mod, "_detect_project_root", return_value=tmp_path),
        patch.object(deploy_mod, "_detect_runtime_hints", return_value={}),
    ):
        result = CliRunner().invoke(deploy_mod.deploy_app, ["init"], input="\n" * 20)

    assert result.exit_code == 0, result.output
    assert (tmp_path / ".navig" / "deploy.yaml").exists()
    assert "navig deploy run --dry-run" in result.output
    assert "navig host deploy" not in result.output
