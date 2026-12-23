"""`navig install remove <id>` must remove an installed block.

`_dest_for` installs blocks under ``store_dir()/blocks/<id>``, but ``remove_asset`` only
searched ``skills/`` and the spaces dir, so a block the HANDBOOK says this command removes
was reported "not installed" — and the command still exited 0.
"""
from __future__ import annotations

from typer.testing import CliRunner

from navig.commands.install import install_app


def test_an_installed_block_is_removed(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "cfg"))
    block = tmp_path / "store" / "blocks" / "my-block"
    block.mkdir(parents=True)
    (block / "block.yaml").write_text("id: my-block\n", encoding="utf-8")

    result = CliRunner().invoke(install_app, ["remove", "block:my-block", "--force"])

    assert result.exit_code == 0, result.output
    assert not block.exists(), "reported success but the block is still on disk"


def test_removing_something_not_installed_exits_2(tmp_path, monkeypatch):
    monkeypatch.setenv("NAVIG_STORE_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "cfg"))

    result = CliRunner().invoke(install_app, ["remove", "ghost"])

    assert result.exit_code == 2, result.output
    assert "not installed" in " ".join(result.output.split())
