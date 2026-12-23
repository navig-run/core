"""The MCP servers ``navig mcp search`` / ``install`` know by name.

Every entry was checked against its registry (npm or PyPI) on 2026-12-19: the
package exists and is not marked deprecated. The list it replaces named eleven
packages of which nine were archived, deprecated or never published (``server-fetch``
is a Python package; ``server-sqlite`` 404s on npm), so most installs failed or
pulled unmaintained code. ``tests/test_mcp_catalog.py`` keeps the shape honest;
re-check the registry before adding an entry.

``env`` maps an environment variable the server reads to a ``vault://`` reference.
The value is resolved from the vault when the server starts — it is never written
to ``mcp_servers.json`` and never printed. Store it with
``navig vault set <that vault:// reference>`` first.
"""

from __future__ import annotations

from typing import Any

CATALOG: tuple[dict[str, Any], ...] = (
    {
        "name": "filesystem",
        "description": "Read and write files inside the directories you allow",
        "type": "npm",
        "package": "@modelcontextprotocol/server-filesystem",
        "args": ["{home}"],
    },
    {
        "name": "memory",
        "description": "Persistent knowledge-graph memory across sessions",
        "type": "npm",
        "package": "@modelcontextprotocol/server-memory",
    },
    {
        "name": "sequential-thinking",
        "description": "Step-by-step reasoning scratchpad for hard problems",
        "type": "npm",
        "package": "@modelcontextprotocol/server-sequential-thinking",
    },
    {
        "name": "fetch",
        "description": "Fetch a web page and return it as markdown",
        "type": "python",
        "package": "mcp-server-fetch",
        "module": "mcp_server_fetch",
    },
    {
        "name": "git",
        "description": "Read, search and change a local Git repository",
        "type": "python",
        "package": "mcp-server-git",
        "module": "mcp_server_git",
    },
    {
        "name": "time",
        "description": "Current time and time-zone conversion",
        "type": "python",
        "package": "mcp-server-time",
        "module": "mcp_server_time",
    },
    {
        "name": "playwright",
        "description": "Drive a real browser: navigate, click, type, read the page",
        "type": "npm",
        "package": "@playwright/mcp",
    },
    {
        "name": "brave-search",
        "description": "Web and news search through the Brave Search API",
        "type": "npm",
        "package": "@brave/brave-search-mcp-server",
        "env": {"BRAVE_API_KEY": "vault://brave/api_key"},
    },
    {
        "name": "notion",
        "description": "Search and edit pages and databases in a Notion workspace",
        "type": "npm",
        "package": "@notionhq/notion-mcp-server",
        "env": {"NOTION_TOKEN": "vault://notion/token"},
    },
    {
        "name": "context7",
        "description": "Up-to-date library and framework documentation for coding",
        "type": "npm",
        "package": "@upstash/context7-mcp",
    },
    {
        "name": "sentry",
        "description": "Sentry issues, events and releases",
        "type": "npm",
        "package": "@sentry/mcp-server",
        "env": {"SENTRY_ACCESS_TOKEN": "vault://sentry/token"},
    },
    {
        "name": "supabase",
        "description": "Supabase projects: tables, SQL, logs and edge functions",
        "type": "npm",
        "package": "@supabase/mcp-server-supabase",
        "env": {"SUPABASE_ACCESS_TOKEN": "vault://supabase/token"},
    },
)


def search(query: str) -> list[dict[str, Any]]:
    """Entries whose name or description contains *query* (all of them for an empty one)."""
    q = (query or "").strip().lower()
    return [dict(e) for e in CATALOG if not q or q in e["name"].lower() or q in e["description"].lower()]


def get(name: str) -> dict[str, Any] | None:
    """The entry named exactly *name*, or ``None``."""
    for entry in CATALOG:
        if entry["name"] == name:
            return dict(entry)
    return None
