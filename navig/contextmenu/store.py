"""Where the manager keeps its evidence.

Everything lives under ``<navig config>/contextmenu`` — deliberately *outside* any
plugin or installation directory, because the one thing restoration data must
survive is an upgrade or an uninstall of the thing that wrote it.

::

    ~/.navig/contextmenu/
      transactions/<tx-id>.json     one file per change, with before/after values
      index.jsonl                   append-only summary line per transaction
      snapshots/<ts>-<tx-id>.json   the captured originals for one plan
      recovery/recover-<tx-id>.ps1  standalone undo, no NAVIG required
      profiles/custom.json          user-defined profiles
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from navig.platform.paths import config_dir

#: How many transaction files to keep. The index keeps a line per change for far
#: longer; the full records are the bulky part and 50 covers any realistic undo.
KEEP_TRANSACTIONS = 50


def data_dir() -> Path:
    """The manager's evidence directory (created on demand)."""
    override = os.environ.get("NAVIG_CONTEXTMENU_DIR")
    root = Path(override) if override else config_dir() / "contextmenu"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _write_atomic(path: Path, text: str) -> Path:
    """Write *text* to *path* so a crash never leaves a half-written file.

    The temp file is created in the same directory so the final ``os.replace`` is
    atomic on every platform (a cross-volume rename is not).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return path


@dataclass
class Store:
    """Filesystem store for transactions, snapshots, recovery scripts and profiles."""

    root: Path | None = None

    def __post_init__(self) -> None:
        self.root = Path(self.root) if self.root else data_dir()
        self.transactions = self.root / "transactions"
        self.snapshots = self.root / "snapshots"
        self.recovery = self.root / "recovery"
        self.profiles = self.root / "profiles"
        # Copies of anything this manager had to read from outside its own directory
        # (the devtools deployment in %LOCALAPPDATA%). Archive-only: nothing writes here
        # except `archive_legacy`, and nothing outside this tree is ever modified.
        self.legacy = self.root / "legacy"
        for directory in (
            self.transactions,
            self.snapshots,
            self.recovery,
            self.profiles,
            self.legacy,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    @property
    def legacy_root(self) -> Path:
        """Alias kept explicit: the archive root, never the live deployment."""
        return self.legacy

    @property
    def tools_file(self) -> Path:
        """Per-tool on/off overrides for the generated catalogue."""
        return self.root / "tools.json"

    # -- per-tool on/off ---------------------------------------------------

    def load_tool_overrides(self) -> dict[str, list[str]]:
        """Tool ids the operator turned on or off, tolerant of a bad file.

        Only ids are stored; labels, commands and risk live in the catalogue. A
        missing or unreadable file means "no overrides", i.e. the default catalogue —
        never a half-parsed file that would silently hide tools nobody turned off.
        """
        path = self.tools_file
        if not path.is_file():
            return {"enabled": [], "disabled": []}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"enabled": [], "disabled": []}
        return {
            "enabled": [str(item) for item in payload.get("enabled") or []],
            "disabled": [str(item) for item in payload.get("disabled") or []],
        }

    def save_tool_overrides(self, payload: dict[str, list[str]]) -> Path:
        clean = {
            "version": 1,
            "enabled": sorted({str(item) for item in payload.get("enabled") or []}),
            "disabled": sorted({str(item) for item in payload.get("disabled") or []}),
        }
        return _write_atomic(self.tools_file, json.dumps(clean, indent=2) + "\n")

    def set_tool_enabled(self, tool_id: str, *, enabled: bool) -> dict[str, list[str]]:
        """Record one tool's on/off choice and return the whole override set."""
        current = self.load_tool_overrides()
        enabled_ids = set(current["enabled"])
        disabled_ids = set(current["disabled"])
        if enabled:
            enabled_ids.add(tool_id)
            disabled_ids.discard(tool_id)
        else:
            disabled_ids.add(tool_id)
            enabled_ids.discard(tool_id)
        payload = {"enabled": sorted(enabled_ids), "disabled": sorted(disabled_ids)}
        self.save_tool_overrides(payload)
        return payload

    # -- transactions ------------------------------------------------------

    def save_transaction(self, payload: dict[str, Any]) -> Path:
        tx_id = str(payload["id"])
        path = _write_atomic(
            self.transactions / f"{tx_id}.json",
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        )
        line = json.dumps(
            {
                "id": tx_id,
                "created_at": payload.get("created_at"),
                "profile": payload.get("profile"),
                "status": payload.get("status"),
                "operations": len(payload.get("operations") or []),
                "edits": len(payload.get("edits") or []),
                "rollback_of": payload.get("rollback_of"),
                "owner": payload.get("owner"),
            },
            ensure_ascii=False,
        )
        with (self.root / "index.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line + "\n")
        self._prune()
        return path

    def _prune(self) -> None:
        records = sorted(self.transactions.glob("*.json"))
        for stale in records[:-KEEP_TRANSACTIONS]:
            stale.unlink(missing_ok=True)

    def load_transaction(self, tx_id: str) -> dict[str, Any]:
        path = self.transactions / f"{tx_id}.json"
        if not path.is_file():
            raise KeyError(f"unknown transaction: {tx_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def list_transactions(self, limit: int = 50) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for path in sorted(self.transactions.glob("*.json"), reverse=True)[:limit]:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            out.append(
                {
                    "id": payload.get("id"),
                    "created_at": payload.get("created_at"),
                    "profile": payload.get("profile"),
                    "status": payload.get("status"),
                    "operations": len(payload.get("operations") or []),
                    "edits": len(payload.get("edits") or []),
                    "rollback_of": payload.get("rollback_of"),
                    "owner": payload.get("owner"),
                    "verified": payload.get("verified"),
                }
            )
        return out

    def latest_transaction(self, *, applied_only: bool = True) -> dict[str, Any] | None:
        for record in self.list_transactions():
            if applied_only and record.get("status") not in ("applied", "verified"):
                continue
            try:
                return self.load_transaction(str(record["id"]))
            except (KeyError, OSError, json.JSONDecodeError):
                continue
        return None

    # -- snapshots ---------------------------------------------------------

    def save_snapshot(self, tx_id: str, payload: dict[str, Any]) -> Path:
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        return _write_atomic(
            self.snapshots / f"{stamp}-{tx_id}.json",
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        )

    # -- recovery ----------------------------------------------------------

    def save_recovery_script(self, tx_id: str, script: str) -> Path:
        return _write_atomic(
            self.recovery / f"recover-{tx_id}.ps1", script.replace("\r\n", "\n")
        )

    # -- profiles ----------------------------------------------------------

    def load_custom_profiles(self) -> list[Any]:
        from navig.contextmenu.policy import Intent, Profile, ToolGroup, ToolItem

        path = self.profiles / "custom.json"
        if not path.is_file():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        out: list[Profile] = []
        for raw in payload.get("profiles") or []:
            from navig.contextmenu.model import Context

            tools = []
            for group in raw.get("tools") or []:
                items = tuple(
                    ToolItem(
                        key=str(item.get("key", "")),
                        label=str(item.get("label", "")),
                        command=str(item.get("command", "")),
                        contexts=tuple(
                            Context(c) for c in item.get("contexts") or ["files"]
                        ),
                        reuse=str(item.get("reuse", "")),
                    )
                    for item in group.get("items") or []
                )
                tools.append(
                    ToolGroup(
                        key=str(group.get("key", "")),
                        label=str(group.get("label", "")),
                        icon=str(group.get("icon", "")),
                        items=items,
                    )
                )
            out.append(
                Profile(
                    id=str(raw.get("id", "")),
                    label=str(raw.get("label", "")),
                    description=str(raw.get("description", "")),
                    intents=[Intent.from_dict(i) for i in raw.get("intents") or []],
                    tools=tools,
                    builtin=False,
                )
            )
        return out

    def save_custom_profile(self, profile: Any) -> Path:
        path = self.profiles / "custom.json"
        payload: dict[str, Any] = {"version": 1, "profiles": []}
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                payload = {"version": 1, "profiles": []}
        existing = [
            p for p in payload.get("profiles") or [] if p.get("id") != profile.id
        ]
        existing.append(profile.to_dict())
        payload["profiles"] = existing
        return _write_atomic(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")

    # -- export / import ---------------------------------------------------

    def export_document(self, inventory: Any, profile: Any = None) -> dict[str, Any]:
        """A portable configuration document.

        It carries the *intents* and the discovered inventory summary — never
        absolute registry paths that would be replayed blindly on another machine.
        """
        return {
            "kind": "navig-context-menu-config",
            "version": 1,
            "exported_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "machine": os.environ.get("COMPUTERNAME", ""),
            "user": os.environ.get("USERNAME", ""),
            "profile": profile.to_dict() if profile else None,
            "inventory": {
                "stats": inventory.stats,
                "entries": [
                    {
                        "id": e.id,
                        "label": e.label,
                        "context": e.context.value,
                        "enabled": e.enabled,
                        "handler": e.handler.value,
                    }
                    for e in inventory.entries
                ],
            },
        }
