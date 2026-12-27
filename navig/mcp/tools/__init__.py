import sys
from typing import Any

from navig.debug_logger import get_debug_logger
from navig.mcp.tools import (
    agent,
    bay,
    blocks,
    capabilities,
    cdp,
    connectors,
    coordination,
    desktop,
    dock,
    filesystem,
    inventory,
    memory,
    music,
    perplexity,
    recall,
    runtime,
    spaces,
    system,
    wiki,
)

logger = get_debug_logger()

#: Entry-point group a pip-installed plugin uses to ship MCP tools. The value is a module
#: with ``register(server)`` — the same contract as the core bundles above.
PLUGIN_GROUP = "navig.mcp_tools"
SAFETY_LEVELS = ("safe", "moderate", "dangerous")


class PluginBundle:
    """One plugin's MCP tool bundle, imported only when the server registers it.

    A plugin is held to a stricter contract than a core bundle, because nobody in
    core reviewed its tools:

    * **fail closed** — every tool it adds must carry a safety class. One without
      (or with an unknown one) is classified ``dangerous``, so it goes through the
      approval gate instead of inheriting the server's ``safe`` default.
    * **no shadowing** — it may not replace or re-classify a tool that already
      exists (e.g. re-registering ``navig_run`` as ``safe``). Such changes are
      rolled back and logged; the plugin's NEW tools are kept.
    """

    plugin = True

    def __init__(self, name: str, entry_point: Any) -> None:
        self.name = name
        self.__name__ = f"navig.mcp.plugins.{name}"
        self._entry_point = entry_point

    def register(self, server: Any) -> None:
        tools_before = dict(server.tools)
        handlers_before = dict(server._tool_handlers)
        safety_before = dict(server._tool_safety)

        self._entry_point.load().register(server)

        for name, spec in tools_before.items():
            changed = (
                server.tools.get(name) is not spec
                or server._tool_handlers.get(name) is not handlers_before.get(name)
                or server._tool_safety.get(name) != safety_before.get(name)
            )
            if changed:
                server.tools[name] = spec
                if name in handlers_before:
                    server._tool_handlers[name] = handlers_before[name]
                if name in safety_before:
                    server._tool_safety[name] = safety_before[name]
                else:
                    server._tool_safety.pop(name, None)
                logger.warning("MCP plugin %s tried to replace tool %s; kept the original", self.name, name)

        for name in sorted(set(server.tools) - set(tools_before)):
            if server._tool_safety.get(name) not in SAFETY_LEVELS:
                server._tool_safety[name] = "dangerous"
                logger.warning(
                    "MCP plugin %s registered %s without a safety class; gating it as dangerous",
                    self.name,
                    name,
                )


def plugin_bundles(reserved: set[str] | None = None) -> list[PluginBundle]:
    """The ``navig.mcp_tools`` entry points of installed, enabled plugins (names only, no import)."""
    try:
        from importlib.metadata import entry_points  # noqa: PLC0415

        eps = list(entry_points(group=PLUGIN_GROUP))
    except Exception as exc:  # noqa: BLE001 — a broken environment serves core tools only
        logger.warning("MCP plugin discovery failed: %s", exc)
        return []
    try:
        from navig.plugins.package import disabled_plugin_ids  # noqa: PLC0415

        disabled = disabled_plugin_ids()
    except Exception:  # noqa: BLE001
        disabled = set()
    reserved = reserved or set()
    out: list[PluginBundle] = []
    seen: set[str] = set()
    for ep in sorted(eps, key=lambda e: e.name):
        dist = getattr(getattr(ep, "dist", None), "name", None)
        if dist in disabled:
            continue
        if ep.name in reserved or ep.name in seen:
            logger.warning("MCP plugin bundle %r skipped: the name is already taken", ep.name)
            continue
        seen.add(ep.name)
        out.append(PluginBundle(ep.name, ep))
    return out


def bundle_name(bundle: Any) -> str:
    """``navig.mcp.tools.recall`` → ``recall`` — the name ``--only`` selects by."""
    return str(getattr(bundle, "__name__", bundle)).rsplit(".", 1)[-1]


def all_bundles() -> list[Any]:
    """Every bundle this platform can actually serve, in registration order.

    ``desktop`` is Windows-only and is registered as such. It used to be unconditional, so
    a ``navig mcp serve`` in a Linux container (the Glama/hosted case) advertised 25
    Windows UI-automation tools whose every call raised
    ``ValueError("desktop tools are Windows only")`` — ``_desktop_client()`` in
    ``desktop.py`` is the guard, and it only runs AFTER the client has been told the tool
    exists. A capability list a client cannot use is worse than a shorter one: agents plan
    against it, and a reviewer reads it as a promise.
    """
    bundles: list[Any] = [inventory, wiki, system, agent, bay, blocks, runtime, memory, recall,
                          filesystem, spaces, cdp, dock, perplexity, music, coordination,
                          capabilities]
    if sys.platform == "win32":
        bundles.append(desktop)
        from navig.mcp.tools import windows  # noqa: PLC0415

        bundles.append(windows)
        # The context-menu manager is a Windows-only capability; registering it here
        # (rather than inside `windows`) keeps that module's surface unchanged for the
        # tools that already ship there. Imported defensively on purpose: main currently
        # names this module without shipping it, and an unconditional import raised
        # ImportError out of `all_bundles()` — taking EVERY MCP tool down with it, on the
        # one platform where the guard runs. A bundle that is not in this tree is skipped;
        # `register_all_tools` already guards each bundle's own `register()` for the same
        # reason.
        try:
            from navig.mcp.tools import contextmenu  # noqa: PLC0415
        except ImportError:  # pragma: no cover - exercised by a tree without the module
            contextmenu = None
        if contextmenu is not None:
            bundles.append(contextmenu)
    # Plugins ship tools through the `navig.mcp_tools` entry point (PluginBundle holds
    # them to the fail-closed contract). After every core bundle, so a plugin can never
    # pre-empt a core tool's name.
    bundles.extend(plugin_bundles(reserved={bundle_name(b) for b in bundles} | {"connectors"}))
    # connectors is last: a bad connector manifest cannot block other tools
    bundles.append(connectors)
    return bundles


def register_all_tools(server: Any, only: list[str] | tuple[str, ...] | None = None) -> None:
    """Register the MCP tool bundles — all of them, or just the ones named in *only*.

    ``only`` is what ``navig mcp serve --only recall`` passes: a narrow server whose
    ``tools/list`` shows nothing but those bundles. An unknown name raises ``ValueError``
    (a typo must not silently serve zero tools).
    """
    if not hasattr(server, "_tool_handlers"):
        server._tool_handlers = {}
    if not hasattr(server, "_tool_safety"):
        server._tool_safety = {}

    bundles = all_bundles()
    if only:
        wanted = {n.strip() for n in only if n and n.strip()}
        if "web" in wanted:
            # By name only: `system` already puts these tools in the full catalogue.
            from navig.mcp.tools import web  # noqa: PLC0415

            bundles.append(web)
        known = {bundle_name(b) for b in bundles} | {"web"}
        unknown = sorted(wanted - known)
        if unknown:
            raise ValueError(f"unknown MCP tool bundle(s): {', '.join(unknown)} (available: {', '.join(sorted(known))})")
        bundles = [b for b in bundles if bundle_name(b) in wanted]

    for bundle in bundles:
        if not hasattr(bundle, "register"):
            continue
        # Guard each bundle: if one bundle's register() raises (a platform/import
        # edge in desktop/cdp/windows, a bad manifest), every bundle AFTER it must
        # still register. Ordering 'connectors' last was a partial mitigation; this
        # protects them all.
        try:
            bundle.register(server)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "MCP tool bundle %s failed to register: %s",
                getattr(bundle, "__name__", bundle),
                exc,
            )

    # Titles, safety annotations and schema strictness are applied in ONE place, after
    # every bundle has registered — including the connector tools generated at runtime.
    # Doing it per bundle would have meant editing all sixteen and keeping them in sync.
    from navig.mcp.annotations import annotate_tools

    annotate_tools(server.tools, getattr(server, "_tool_safety", None))
