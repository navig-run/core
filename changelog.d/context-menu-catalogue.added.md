- **The context-menu toolbox is generated, sorted and fully switchable** — `NAVIG
  Tools` is no longer a hand-written list. `core/tools/gen_tool_catalog.py` derives
  `navig/contextmenu/tool_catalog.py` from the devtools manifest, the command manifest and
  the vendor registrations, so a new NAVIG command reaches the menu by regenerating, not by
  editing the profile. `navig system context-menu tools --json` lists every row with its
  contexts, required program, submenu and live state (`shown`/`off`/`opt-in`/
  `missing-program`/`over-limit`/`palette-only`); `hide`/`unhide` accept a catalogue id and
  remember the choice in `~/.navig/contextmenu/tools.json`; `exec` runs one tool exactly as
  its menu entry would. Windows renders at most 16 items from one registry cascade
  (measured), so the menu is **two sibling one-level roots** — `NAVIG Tools` (open · edit ·
  convert) and `NAVIG Actions` (clipboard · git · network · dev · diagnostics · tweaks) —
  with the cap enforced and reported by the planner instead of letting the shell drop items
  silently. Per-file-type menus now cover Image, Audio, PDF, Video, Archive, Code and Docs,
  register only tools whose programs exist, and — after a real defect was found and fixed —
  use the shell's `%1` placeholder instead of a literal `{TARGET}`. Anchor reads the same
  catalogue: its Command Center lists every tool under `NAVIG · <Category>` (with a target
  step for tools that act on a file) and its Context menu settings pane gains a browser to
  add a tool the profile does not ship by default.
- **Third-party menus folded, not duplicated** — Easy Context Menu's own `Tools` submenu
  (Reduce Memory, Copy IP) is registered verbatim under `NAVIG Actions` and its vendor root
  is hidden per user; PowerToys File Locksmith's handler is blocked per user because
  NAVIG's own Unlock File replaces it; TeraCopy's duplicate stays resolved by a per-user
  `LegacyDisable`. The desktop/folder-background menu now holds NAVIG's two roots and no
  third NAVIG-adjacent menu. `core/tools/probe-menu.ps1` gained `-Background` so that
  surface can be read back too.
- **Classic menu switch** — the Windows 11 menu draws a “Loading…” row for every shell
  extension that has not answered yet, so it opens tall and collapses item by item.
  `navig system context-menu classic --yes` switches the shell to the synchronous classic
  menu (one reversible `HKCU` value, also in Anchor's Context menu pane), where NAVIG's
  full toolbox renders in one pass; `--off`/`rollback` restores the modern menu.
