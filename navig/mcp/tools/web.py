"""The ``web`` bundle: read and search the public web, and nothing else.

``navig mcp serve -t stdio --only web`` is what a client connects when its agent should
read pages. The ``system`` bundle has the same two tools, but beside ``navig_run_command``,
which runs any NAVIG verb.

A page read here comes back with its evidence (address, time, passage), so a client can
keep a copy to check later. ``navig config set web.read.adaptive false`` still turns that off.

Selected by name only: the full catalogue already has these tools through ``system``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from navig.mcp.tools import system

_TOOLS = ("navig_web_fetch", "navig_web_search")


def _web_fetch(server: Any, args: dict[str, Any]) -> dict[str, Any]:
    # A longer read would be replaced by a summary in the client, and its evidence lost.
    # The result says `truncated`, so the caller knows the page went on.
    if args.get("max_chars"):
        args = {**args, "max_chars": min(int(args["max_chars"]), system._EVIDENCE_MAX_CHARS)}
    return system._tool_web_fetch(server, args, evidence=True)


def register(server: Any) -> None:
    """Register the two web tools, with the definitions ``system`` owns.

    Only the default length differs: it is what a kept page may be.
    """
    source = SimpleNamespace(tools={}, _tool_handlers={}, _tool_safety={})
    system.register(source)
    for attr in ("_tool_handlers", "_tool_safety"):
        if not hasattr(server, attr):
            setattr(server, attr, {})
    for name in _TOOLS:
        server.tools[name] = source.tools[name]
        server._tool_handlers[name] = source._tool_handlers[name]
        server._tool_safety[name] = source._tool_safety[name]
    schema = server.tools["navig_web_fetch"]["inputSchema"]
    schema["properties"]["max_chars"]["default"] = system._EVIDENCE_MAX_CHARS
    server._tool_handlers["navig_web_fetch"] = _web_fetch
