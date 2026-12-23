"""The MCP registry entry and the MCPB bundle must launch the stdio server, not the root CLI.

`packaging/mcp/server.json` is what registry clients follow to start NAVIG, and
`packaging/mcpb/` is the desktop bundle. Both must spell `navig mcp serve --transport stdio`:
the bare `navig` console entry starts the root CLI, so a client that launches it never gets
an MCP handshake.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import tomllib

REPO = Path(__file__).resolve().parents[3]
SERVER_JSON = REPO / "packaging" / "mcp" / "server.json"
MCPB = REPO / "packaging" / "mcpb"


def _argv(arguments: list[dict]) -> list[str]:
    argv: list[str] = []
    for arg in arguments:
        if arg["type"] == "named":
            argv.append(arg["name"])
            if "value" in arg:
                argv.append(arg["value"])
        else:
            argv.append(arg["value"])
    return argv


def test_registry_package_launches_the_stdio_server() -> None:
    server = json.loads(SERVER_JSON.read_text(encoding="utf-8"))
    (package,) = server["packages"]
    # runtimeHint names the package runtime (uvx for PyPI), not the package's own binary.
    assert package["runtimeHint"] == "uvx"
    assert _argv(package.get("packageArguments", [])) == ["mcp", "serve", "--transport", "stdio"]
    assert package["transport"]["type"] == "stdio"
    assert package["version"] == server["version"]


def test_uv_bundle_ships_its_project_metadata() -> None:
    manifest = json.loads((MCPB / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["server"]["type"] == "uv"
    # MCPB v0.4: a uv bundle must carry pyproject.toml so the host can build the runtime.
    pyproject = tomllib.loads((MCPB / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["requires-python"] == manifest["compatibility"]["runtimes"]["python"]
    assert (MCPB / manifest["server"]["entry_point"]).is_file()


def test_bundle_version_pins_agree() -> None:
    manifest = json.loads((MCPB / "manifest.json").read_text(encoding="utf-8"))
    main_py = (MCPB / "src" / "main.py").read_text(encoding="utf-8")
    pin = re.search(r'^PIN = "navig==([^"]+)"$', main_py, re.MULTILINE)
    assert pin is not None
    args = manifest["server"]["mcp_config"]["args"]
    assert f"navig=={pin.group(1)}" in args
    assert pin.group(1) == manifest["version"]
