"""The MCP catalog installs maintained packages, runs them the right way, and keeps keys in the vault."""

from __future__ import annotations

import pytest
import typer

from navig import mcp_catalog
from navig import mcp_manager as mm

#: Packages that were in the old hard-coded list and are archived, deprecated or
#: never published (checked on npm 2026-12-19). None may come back.
_DEAD = {
    "@modelcontextprotocol/server-github",
    "@modelcontextprotocol/server-sqlite",
    "@modelcontextprotocol/server-brave-search",
    "@modelcontextprotocol/server-puppeteer",
    "@modelcontextprotocol/server-fetch",
    "@modelcontextprotocol/server-slack",
    "@modelcontextprotocol/server-postgres",
    "@modelcontextprotocol/server-gdrive",
    "@modelcontextprotocol/server-google-maps",
}


def test_every_entry_is_well_formed_and_unique():
    names = [e["name"] for e in mcp_catalog.CATALOG]
    assert len(names) == len(set(names)) and len(names) >= 10
    for e in mcp_catalog.CATALOG:
        assert e["type"] in {"npm", "python"}
        assert e["package"] and e["package"] not in _DEAD
        if e["type"] == "python":
            assert e["module"].isidentifier(), e["name"]
        for ref in (e.get("env") or {}).values():
            assert ref.startswith("vault://"), "a catalog entry carries a reference, never a value"


def test_search_and_exact_get():
    assert len(mcp_catalog.search("")) == len(mcp_catalog.CATALOG)
    assert [e["name"] for e in mcp_catalog.search("BROWSER")] == ["playwright"]
    assert mcp_catalog.get("fetch")["module"] == "mcp_server_fetch"
    assert mcp_catalog.get("fet") is None


@pytest.fixture
def manager(tmp_path, monkeypatch):
    m = mm.MCPManager(config_dir=tmp_path)

    class _Done:
        returncode = 0
        stdout = stderr = ""

    monkeypatch.setattr(mm.subprocess, "run", lambda *a, **k: _Done())
    monkeypatch.setattr(mm, "decode_console_result", lambda r: r)
    monkeypatch.setattr(mm.shutil, "which", lambda name: f"/bin/{name}")
    return m


def test_a_python_server_runs_by_its_module_name(manager):
    e = mcp_catalog.get("fetch")
    assert manager.install_server(e["name"], e["package"], e["type"], module=e["module"])
    assert manager.servers["fetch"].config["args"] == ["-m", "mcp_server_fetch"]


def test_install_stores_the_reference_and_expands_home(manager, tmp_path, monkeypatch):
    monkeypatch.setattr(mm.Path, "home", lambda: tmp_path)
    assert manager.install_server("brave-search", "@brave/brave-search-mcp-server",
                                  env={"BRAVE_API_KEY": "vault://brave/api_key"})
    assert manager.servers["brave-search"].config["env"] == {"BRAVE_API_KEY": "vault://brave/api_key"}
    assert manager.install_server("filesystem", "@modelcontextprotocol/server-filesystem", extra_args=["{home}"])
    assert manager.servers["filesystem"].config["args"][-1] == str(tmp_path)


def test_start_resolves_the_vault_reference(monkeypatch):
    monkeypatch.setattr("navig.vault.federation_client.resolve",
                        lambda ref: "secret-value" if ref == "vault://brave/api_key" else (_ for _ in ()).throw(KeyError(ref)))
    assert mm._resolve_env("x", {"BRAVE_API_KEY": "vault://brave/api_key", "PLAIN": "1"}) == {
        "BRAVE_API_KEY": "secret-value", "PLAIN": "1"}


def test_a_missing_key_refuses_the_start_without_spawning(monkeypatch):
    def missing(ref):
        raise KeyError(ref)

    monkeypatch.setattr("navig.vault.federation_client.resolve", missing)
    spawned = []
    monkeypatch.setattr(mm.subprocess, "Popen", lambda *a, **k: spawned.append(a))
    hints = []
    monkeypatch.setattr(mm.ch, "info", hints.append)
    server = mm.MCPServer("brave-search", {"command": "npx", "args": ["x"],
                                           "env": {"BRAVE_API_KEY": "vault://brave/api_key"}})
    assert server.start() is False
    assert spawned == []
    # The advice must be a command that exists: `vault set <path>`, with no --key.
    assert "navig vault set vault://brave/api_key " in hints[0] and "--key" not in hints[0]


def test_install_refuses_a_name_that_is_not_exact(monkeypatch):
    from navig.commands import mcp as cmd

    installed = []

    class _M:
        def install_server(self, **kw):
            installed.append(kw)
            return True

    monkeypatch.setattr(cmd, "_get_mcp_manager", lambda: _M())
    with pytest.raises(typer.Exit) as exc:
        cmd.install_mcp_cmd("fet", {})
    assert exc.value.exit_code == 2 and installed == []


def test_a_failed_install_exits_non_zero(monkeypatch):
    from navig.commands import mcp as cmd

    class _M:
        def install_server(self, **kw):
            return False

    monkeypatch.setattr(cmd, "_get_mcp_manager", lambda: _M())
    with pytest.raises(typer.Exit) as exc:
        cmd.install_mcp_cmd("fetch", {})
    assert exc.value.exit_code == 1
