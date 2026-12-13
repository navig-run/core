- **Windows context menus** — `navig system context-menu` audits every Explorer right-click
  registration (files, folders, folder background, drives, navigation pane, legacy
  `ContextMenuHandlers`, packaged extensions), classifies what is broken or duplicated, and
  applies a **profile** instead of a one-off registry script. `plan` prints the exact
  before/after diff first; `apply` snapshots every value it will replace, writes, reads it back
  and records a transaction; `rollback` restores the snapshot and refuses when the registry
  drifted since. Hides and renames are per-user overrides in `HKCU`, so no vendor key, COM
  registration or application is touched, and each transaction emits a standalone PowerShell
  recovery script under `~/.navig/contextmenu/` that works without NAVIG. The same engine backs
  the `desktop_context_menu_audit|plan|apply|verify|rollback|status` MCP tools (apply and
  rollback are `dangerous`, approval-gated and require `confirm: true`) and a panel in NAVIG OS
  › Settings › Developer. `developer-optimized` hides broken and redundant launchers, keeps
  `Permanently Delete`, `Delete`, `Open with Code`, `Compress`, BitLocker and one `TeraCopy`
  entry, relabels BleachBit to *Destruct (BleachBit)* without touching its shred command, and
  registers the surviving developer tools under a single `NAVIG Tools` submenu.
