"""Tests for navig.mcp.tools.inventory — register and tool handlers."""
from __future__ import annotations

from unittest.mock import MagicMock

from navig.mcp.tools.inventory import (
    _redact_config,
    _tool_app_info,
    _tool_host_info,
    _tool_list_apps,
    _tool_list_hosts,
    register,
)

# ── helpers ──────────────────────────────────────────────────


def _server(hosts: dict | None = None, apps: dict | None = None) -> MagicMock:
    """Build a mock server whose _config speaks the current ConfigManager API.

    ``hosts`` — dict mapping host_name -> config dict
    ``apps``  — dict mapping app_name  -> config dict (individual app files)
    """
    server = MagicMock()
    server.tools = {}
    server._tool_handlers = {}

    hosts = hosts or {}
    apps = apps or {}

    cfg = server._config
    cfg.list_hosts.return_value = list(hosts.keys())
    cfg.load_host_config.side_effect = lambda name: hosts[name]
    cfg.host_exists.side_effect = lambda name: name in hosts
    cfg.list_apps_from_files.return_value = list(apps.keys())
    cfg.load_app_from_file.side_effect = lambda name: apps.get(name)

    return server


# ── register ──────────────────────────────────────────────────


class TestRegister:
    def test_registers_tool_defs(self):
        server = _server()
        register(server)
        assert "navig_list_hosts" in server.tools
        assert "navig_list_apps" in server.tools
        assert "navig_host_info" in server.tools
        assert "navig_app_info" in server.tools

    def test_registers_handlers(self):
        server = _server()
        register(server)
        assert "navig_list_hosts" in server._tool_handlers
        assert "navig_list_apps" in server._tool_handlers
        assert "navig_host_info" in server._tool_handlers
        assert "navig_app_info" in server._tool_handlers

    def test_tool_schema_has_input_schema(self):
        server = _server()
        register(server)
        assert "inputSchema" in server.tools["navig_list_hosts"]

    def test_tool_schema_has_description(self):
        server = _server()
        register(server)
        assert server.tools["navig_list_hosts"]["description"]


# ── _tool_list_hosts ──────────────────────────────────────────


class TestListHosts:
    def _hosts(self):
        return {
            "web": {"host": "192.168.1.1", "user": "admin", "port": 22},
            "db": {"host": "192.168.1.2", "user": "root", "port": 5432},
        }

    def test_returns_all_hosts(self):
        server = _server(hosts=self._hosts())
        result = _tool_list_hosts(server, {})
        names = [r["name"] for r in result]
        assert "web" in names
        assert "db" in names

    def test_no_hosts_returns_empty_list(self):
        server = _server(hosts={})
        result = _tool_list_hosts(server, {})
        assert result == []

    def test_filter_matches_substring(self):
        server = _server(hosts=self._hosts())
        result = _tool_list_hosts(server, {"filter": "we"})  # matches "web"
        assert len(result) == 1
        assert result[0]["name"] == "web"

    def test_filter_no_match_returns_empty(self):
        server = _server(hosts=self._hosts())
        result = _tool_list_hosts(server, {"filter": "zzz"})
        assert result == []

    def test_result_has_expected_keys(self):
        server = _server(hosts=self._hosts())
        result = _tool_list_hosts(server, {})
        assert result, "result was empty, so the loop below asserted nothing"
        for item in result:
            assert "name" in item
            assert "host" in item
            assert "port" in item

    def test_default_port_22(self):
        server = _server(hosts={"x": {"host": "1.2.3.4", "user": "u"}})
        result = _tool_list_hosts(server, {})
        assert result[0]["port"] == 22

    def test_apps_key_included(self):
        server = _server(hosts={"h": {"host": "1.1.1.1", "user": "u", "apps": {"myapp": {}}}})
        result = _tool_list_hosts(server, {})
        assert "myapp" in result[0]["apps"]

    def test_empty_apps_is_empty_list(self):
        server = _server(hosts={"h": {"host": "1.1.1.1", "user": "u"}})
        result = _tool_list_hosts(server, {})
        assert result[0]["apps"] == []

    def test_role_and_hostname_come_from_host_metadata(self):
        """An agent must be able to read what a machine IS, not only where it is.

        Which host is the BRAIN and which is PRODUCTION lived only in hand-written notes,
        so every agent had to guess the role from the host name.
        """
        server = _server(hosts={
            "outpost": {
                "host": "192.0.2.10", "user": "operator",
                "metadata": {"role": "brain", "hostname": "example-host", "os": "Ubuntu 25.10"},
            },
            "legacy": {
                "host": "192.0.2.11", "user": "operator", "hostname": "example-legacy",
            },
        })
        rows = {row["name"]: row for row in _tool_list_hosts(server, {})}
        assert rows["outpost"]["role"] == "brain"
        # Every host file the operator actually has stores the hostname under `metadata`.
        assert rows["outpost"]["hostname"] == "example-host"
        # A host file written before that convention still lists its hostname.
        assert rows["legacy"]["hostname"] == "example-legacy"
        assert rows["legacy"]["role"] is None

    def test_role_absent_is_none_not_an_error(self):
        """Hosts written before the role convention existed must still list cleanly."""
        server = _server(hosts={
            "legacy": {"host": "1.1.1.1", "user": "u"},
            "odd": {"host": "1.1.1.2", "user": "u", "metadata": "not-a-dict"},
        })
        rows = {row["name"]: row for row in _tool_list_hosts(server, {})}
        assert rows["legacy"]["role"] is None
        assert rows["legacy"]["hostname"] is None
        assert rows["odd"]["role"] is None


# ── _tool_list_apps ───────────────────────────────────────────


class TestListApps:
    def _setup(self):
        hosts = {
            "web": {
                "host": "1.1.1.1",
                "user": "u",
                "apps": {"frontend": {"type": "node", "path": "/var/www"}},
            }
        }
        apps = {
            "backend": {"type": "python", "host": "web", "path": "/opt/api"},
        }
        return _server(hosts=hosts, apps=apps)

    def test_returns_global_apps(self):
        server = self._setup()
        result = _tool_list_apps(server, {})
        names = [r["name"] for r in result]
        assert "backend" in names

    def test_returns_host_embedded_apps(self):
        server = self._setup()
        result = _tool_list_apps(server, {})
        names = [r["name"] for r in result]
        assert "frontend" in names

    def test_host_filter_applied_to_global_apps(self):
        server = self._setup()
        result = _tool_list_apps(server, {"host": "web"})
        names = [r["name"] for r in result]
        assert "backend" in names

    def test_host_filter_excludes_wrong_host(self):
        hosts = {"web": {"host": "1.1.1.1", "user": "u", "apps": {}}}
        apps = {"backend": {"type": "python", "host": "other"}}
        server = _server(hosts=hosts, apps=apps)
        result = _tool_list_apps(server, {"host": "web"})
        names = [r["name"] for r in result]
        assert "backend" not in names

    def test_result_has_name_type_host_fields(self):
        server = self._setup()
        result = _tool_list_apps(server, {})
        assert result, "result was empty, so the loop below asserted nothing"
        for item in result:
            assert "name" in item


# ── _tool_host_info ───────────────────────────────────────────


class TestHostInfo:
    def test_known_host_returns_full_info(self):
        server = _server(hosts={"web": {"host": "1.2.3.4", "user": "admin"}})
        result = _tool_host_info(server, {"name": "web"})
        assert result["name"] == "web"
        assert result["host"] == "1.2.3.4"

    def test_unknown_host_returns_error(self):
        server = _server(hosts={"web": {"host": "1.2.3.4"}})
        result = _tool_host_info(server, {"name": "unknown"})
        assert "error" in result

    def test_error_message_includes_name(self):
        server = _server(hosts={})
        result = _tool_host_info(server, {"name": "missing"})
        assert "missing" in result["error"]

    def test_redacts_credentials(self):
        """Non-secret fields survive; every credential-ish field is dropped —
        not just ssh_password/root_password (an api_token used to leak)."""
        hosts = {
            "web": {
                "host": "1.2.3.4",
                "user": "admin",
                "ssh_password": "s3cr3t",
                "api_token": "tok-123",
            }
        }
        result = _tool_host_info(_server(hosts=hosts), {"name": "web"})
        assert result["host"] == "1.2.3.4"  # non-secret preserved
        assert result["user"] == "admin"
        assert "ssh_password" not in result
        assert "api_token" not in result  # pre-fix: leaked


# ── _tool_app_info ────────────────────────────────────────────


class TestAppInfo:
    def test_global_app_found(self):
        apps = {"api": {"type": "python", "host": "web", "path": "/opt/api"}}
        server = _server(apps=apps)
        result = _tool_app_info(server, {"name": "api"})
        assert result["name"] == "api"
        assert result["type"] == "python"

    def test_host_embedded_app_found(self):
        hosts = {"web": {"host": "1.1.1.1", "user": "u", "apps": {"fe": {"type": "node"}}}}
        server = _server(hosts=hosts)
        result = _tool_app_info(server, {"name": "fe"})
        assert result["name"] == "fe"
        assert result["host"] == "web"

    def test_unknown_app_returns_error(self):
        server = _server()
        result = _tool_app_info(server, {"name": "nope"})
        assert "error" in result

    def test_global_app_takes_priority_over_host_app(self):
        apps = {"shared": {"type": "global"}}
        hosts = {"h": {"host": "x", "user": "u", "apps": {"shared": {"type": "local"}}}}
        server = _server(hosts=hosts, apps=apps)
        result = _tool_app_info(server, {"name": "shared"})
        # global apps config is checked first
        assert result["type"] == "global"

    def test_host_embedded_app_redacts_secrets(self):
        """A host-EMBEDDED app config used to be returned raw (no redaction),
        while a file-based app WAS redacted — the asymmetry leaked credentials."""
        hosts = {
            "web": {
                "host": "1.1.1.1",
                "user": "u",
                "apps": {"fe": {"type": "node", "password": "hunter2", "api_key": "sk-x"}},
            }
        }
        result = _tool_app_info(_server(hosts=hosts), {"name": "fe"})  # host-embedded path
        assert result["name"] == "fe"
        assert result["type"] == "node"  # non-secret preserved
        assert "password" not in result  # pre-fix: leaked (raw **app_cfg)
        assert "api_key" not in result

    def test_file_app_redacts_token_and_nested_secret(self):
        """File-based redaction now catches token-style keys (not just 'password')
        and recurses into nested config."""
        apps = {
            "api": {
                "type": "python",
                "auth_token": "t0k",
                "db": {"host": "x", "password": "p"},
            }
        }
        result = _tool_app_info(_server(apps=apps), {"name": "api"})
        assert result["type"] == "python"
        assert "auth_token" not in result  # pre-fix: only 'password' keys were dropped
        assert "password" not in result["db"]  # pre-fix: nested secret leaked


class TestRedactConfig:
    def test_authorization_values_are_dropped(self):
        out = _redact_config(
            {"env": {"AUTHORIZATION": "Bearer x", "PATH": "/bin"},
             "headers": {"Authorization": "Bearer y"}}
        )
        assert out == {"env": {"PATH": "/bin"}, "headers": {}}
