#!/usr/bin/env python3
"""Generate ``core/navig/contextmenu/tool_catalog.py`` from the real sources.

The context menu used to be a hand-maintained list. That list drifted from the
machines it ran on: a legacy devtools group changed, a vendor command moved, and the
profile still registered yesterday's menu. This generator makes the catalogue *data*
again — one row per candidate tool, derived from:

* ``registry/spaces/devtools-space/bin/menu/manifest.json`` — the deployed engine's
  own menu definition (labels, icons, shell classes, which devtools action runs);
* ``core/generated/commands.json`` — the command manifest, so a NAVIG command that
  does not exist cannot reach the menu (a typo becomes a generation error, not a
  dead right-click entry);
* the vendor registrations the profile folds in (terminals, editors, WinDirStat,
  Easy Context Menu), which have no machine-readable source and are declared here;
* the NAVIG utilities that are useful from a palette (``navig config settings`` and
  friends), validated against the same command manifest.

Run from ``core/``::

    py -3.13 tools/gen_tool_catalog.py            # rewrite the catalogue
    py -3.13 tools/gen_tool_catalog.py --check    # fail if it is stale

The profile, the CLI's ``tools`` view and Anchor's palette all read the generated
module. Adding a NAVIG command to the menu means adding one row to ``NAVIG_TOOLS``
below and regenerating — never hand-editing the profile.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CATALOG_PATH = ROOT / "core" / "navig" / "contextmenu" / "tool_catalog.py"
MANIFEST_PATH = ROOT / "registry" / "spaces" / "devtools-space" / "bin" / "menu.manifest.json"
COMMANDS_PATH = ROOT / "core" / "generated" / "commands.json"
DEVTOOLS_PATH = ROOT / "registry" / "spaces" / "devtools-space" / "bin" / "devtools.ps1"

#: Category is the ordering axis (the menu itself stays one level). Labels are what
#: Anchor's palette prefixes, so they read as nouns there and as ordering here.
CATEGORIES: tuple[tuple[str, str], ...] = (
    ("open", "Open"),
    ("edit", "Edit"),
    ("convert", "Convert"),
    ("clipboard", "Clipboard"),
    ("git", "Git"),
    ("network", "Network"),
    ("dev", "Dev"),
    ("diagnostics", "Diagnostics"),
    ("tweaks", "Tweaks"),
)

PWSH = r"C:\Program Files\PowerShell\7\pwsh.exe"
DEVTOOLS = r"%LOCALAPPDATA%\Navig\devtools\devtools.ps1"
SEVEN_ZIP = r"C:\Program Files\7-Zip\7zFM.exe"
CODE = r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe"
GIT_BASH = r"C:\Users\%USERNAME%\scoop\apps\git\current\git-bash.exe"
WARP = r"C:\Program Files\Warp\warp.exe"
WINDIRSTAT = r"C:\Program Files\WinDirStat\WinDirStat.exe"
ECMENU = r"C:\Program Files\Easy Context Menu\EcMenu.exe"
PDF_EDITOR = r"C:\Program Files\PDF-XChange\PDF Editor\PXCEditor.exe"
NAVIG_ICON = r"%USERPROFILE%\.navig\contextmenu\icons\navig.ico"

#: One entry per item in the devtools manifest: which category it belongs in, its
#: position inside that category, and the action's real dependencies. The label and
#: icon still come from the manifest; anything missing here is a generation error,
#: so a new devtools action cannot silently land in the wrong section.
DEVTOOLS_ACTIONS: dict[str, dict] = {
    # Compress — archive handling.
    "extract-here": {
        "category": "convert",
        "order": 10,
        "label": "Extract Here",
        "requires": ("7z.exe",),
        "risk": "medium",
        "keywords": ("unzip", "archive", "7z", "zip"),
    },
    "extract-folder": {
        "category": "convert",
        "order": 20,
        "label": "Extract to Folder",
        "requires": ("7z.exe",),
        "risk": "medium",
        "keywords": ("unzip", "archive"),
    },
    "zip": {
        "category": "convert",
        "order": 30,
        "label": "Add to .zip",
        "requires": ("7z.exe",),
        "risk": "medium",
        "keywords": ("compress", "archive"),
    },
    "7z": {
        "category": "convert",
        "order": 40,
        "label": "Add to .7z",
        "requires": ("7z.exe",),
        "risk": "medium",
        "keywords": ("compress", "archive"),
    },
    "7z-split": {
        "category": "convert",
        "order": 50,
        "label": "Add to .7z (split 4 GB)",
        "requires": ("7z.exe",),
        "risk": "medium",
        "keywords": ("compress", "split", "archive"),
    },
    "open": {
        "category": "open",
        "order": 80,
        "label": "Open in 7-Zip",
        "requires": (SEVEN_ZIP,),
        "risk": "low",
        "keywords": ("archive", "7z"),
        "exec": True,
    },
    # Copy Structure — text on the clipboard.
    "copy-tree": {
        "category": "clipboard",
        "order": 10,
        "label": "Copy Full Tree",
        "risk": "low",
        "keywords": ("folder", "tree", "clipboard"),
    },
    "copy-folders": {
        "category": "clipboard",
        "order": 20,
        "label": "Copy Folders Only",
        "risk": "low",
        "keywords": ("folder", "clipboard"),
    },
    "copy-files": {
        "category": "clipboard",
        "order": 30,
        "label": "Copy File List",
        "risk": "low",
        "keywords": ("files", "list", "clipboard"),
    },
    "copy-sizes": {
        "category": "clipboard",
        "order": 40,
        "label": "Copy Full Tree + Sizes",
        "risk": "low",
        "keywords": ("sizes", "tree", "clipboard"),
    },
    "copy-contents": {
        "category": "clipboard",
        "order": 50,
        "label": "Copy Full Tree + Contents",
        "risk": "low",
        "keywords": ("contents", "tree", "clipboard"),
    },
    # DevTools — mixed, each item gets the category its action belongs to.
    "clone": {
        "category": "git",
        "order": 10,
        "label": "Clone repos (clipboard)",
        "requires": ("git.exe",),
        "risk": "medium",
        "keywords": ("git", "clone", "repository"),
    },
    "open-repo": {
        "category": "git",
        "order": 20,
        "label": "Open repo in browser",
        "requires": ("git.exe",),
        "risk": "low",
        "keywords": ("git", "repository", "browser"),
    },
    "video": {
        "category": "network",
        "order": 10,
        "label": "Download video (yt-dlp)",
        "requires": ("yt-dlp.exe",),
        "risk": "medium",
        "keywords": ("video", "download", "youtube"),
    },
    "image": {
        "category": "network",
        "order": 20,
        "label": "Download image",
        "requires": ("yt-dlp.exe",),
        "risk": "medium",
        "keywords": ("image", "download"),
    },
    "npm": {
        "category": "dev",
        "order": 10,
        "label": "npm tools",
        "requires": ("node.exe",),
        "risk": "medium",
        "keywords": ("node", "npm", "package"),
    },
    "docker": {
        "category": "dev",
        "order": 20,
        "label": "Docker tools",
        "requires": ("docker.exe",),
        "risk": "medium",
        "keywords": ("docker", "container"),
    },
    "ssh": {
        "category": "network",
        "order": 30,
        "label": "SSH here",
        "requires": ("ssh.exe",),
        "risk": "medium",
        "keywords": ("ssh", "remote", "server"),
    },
    "upload": {
        "category": "network",
        "order": 40,
        "label": "Upload folder",
        "requires": ("scp.exe",),
        "risk": "high",
        "keywords": ("upload", "scp", "remote"),
        "default": False,
        "note": "Writes to a remote server; opt-in because a mis-click cannot be undone locally.",
    },
    "deploy": {
        "category": "network",
        "order": 50,
        "label": "Deploy to server",
        "requires": ("scp.exe",),
        "risk": "high",
        "keywords": ("deploy", "remote", "release"),
        "default": False,
        "note": "Writes to a remote server; opt-in because a mis-click cannot be undone locally.",
    },
    "virustotal": {
        "category": "diagnostics",
        "order": 40,
        "label": "Scan with VirusTotal",
        "risk": "high",
        "keywords": ("virus", "malware", "scan", "hash"),
        "default": False,
        "note": "Uploads the file or its hash to a third party; opt-in for privacy.",
    },
    "shorten": {
        "category": "clipboard",
        "order": 60,
        "label": "Shorten URL (clipboard)",
        "risk": "low",
        "keywords": ("url", "shorten", "clipboard"),
    },
}

#: Devtools commands that are not submenu items in the manifest: the flat Unlock verb
#: and the engine's own health check. Both belong in the one menu now.
DEVTOOLS_EXTRA: tuple[dict, ...] = (
    {
        "id": "devtools.unlock",
        "label": "Unlock File (Restart Manager)",
        "action": "unlock",
        "contexts": ("files", "folders"),
        "category": "diagnostics",
        "order": 10,
        "requires": (),
        "risk": "high",
        "icon": r"%SystemRoot%\system32\shell32.dll,47",
        "keywords": ("locked", "unlock", "in use", "restart manager"),
        "note": "Finds the processes holding a file, and can kill them.",
    },
    {
        "id": "devtools.doctor",
        "label": "DevTools doctor",
        "action": "doctor",
        "contexts": ("folders", "folder_background"),
        "category": "diagnostics",
        "order": 20,
        "requires": (),
        "risk": "low",
        # Palette-only: the menu's 16-item cascade budget is spent on real actions, and a
        # health check that prints into a closing console is better run from the palette.
        "palette_only": True,
        "icon": r"%SystemRoot%\system32\imageres.dll,1",
        "keywords": ("doctor", "health", "diagnose", "tools"),
        "note": "Checks the devtools engine and reports what is missing.",
    },
)

#: Tools with no machine-readable source: a vendor registration we fold in, or a
#: launcher that only exists as an install path. `reuse` copies the vendor's own
#: command line from the inventory (the only way to launch a tool registered by an
#: installer that owns its command string).
VENDOR_TOOLS: tuple[dict, ...] = (
    {
        "id": "vendor.vscode",
        "label": "Open with VS Code",
        "command": f'"{CODE}" "{{TARGET}}"',
        "contexts": ("files", "folders", "folder_background"),
        "category": "open",
        "order": 10,
        "requires": (CODE,),
        "risk": "low",
        "icon": f"{CODE},0",
        "keywords": ("code", "editor", "vscode", "open"),
    },
    {
        "id": "vendor.visualstudio",
        "label": "Open with Visual Studio",
        "reuse": "label:Open with Visual Studio",
        "contexts": ("files", "folders", "folder_background"),
        "category": "open",
        "order": 20,
        "requires": (),
        "risk": "low",
        "icon": r"%SystemRoot%\system32\imageres.dll,1",
        "keywords": ("visual studio", "ide", "open", "solution"),
        "note": "Command copied verbatim from the Visual Studio registration.",
    },
    {
        "id": "vendor.cmd",
        "label": "Command Prompt",
        "command": 'cmd.exe /s /k pushd "{TARGET}"',
        "contexts": ("folders", "folder_background"),
        "category": "open",
        "order": 30,
        "requires": (),
        "risk": "low",
        "icon": r"%SystemRoot%\system32\cmd.exe,0",
        "keywords": ("cmd", "console", "terminal", "shell"),
    },
    {
        "id": "vendor.pwsh",
        "label": "PowerShell 7",
        "command": f'"{PWSH}" -NoExit -Command Set-Location -LiteralPath "{{TARGET}}"',
        "contexts": ("folders", "folder_background"),
        "category": "open",
        "order": 40,
        "requires": (PWSH,),
        "risk": "low",
        "icon": r"%SystemRoot%\system32\WindowsPowerShell\v1.0\powershell.exe,0",
        "keywords": ("powershell", "pwsh", "terminal", "shell"),
    },
    {
        "id": "vendor.gitbash",
        "label": "Git Bash",
        "command": f'"{GIT_BASH}" "--cd={{TARGET}}"',
        "contexts": ("folders", "folder_background"),
        "category": "open",
        "order": 50,
        "requires": (GIT_BASH,),
        "risk": "low",
        "icon": f"{GIT_BASH},0",
        "keywords": ("git", "bash", "terminal", "shell"),
        "note": "The live install; the old machine registration pointed at a removed one.",
    },
    {
        "id": "vendor.wsl",
        "label": "WSL",
        "command": 'wsl.exe --cd "{TARGET}"',
        "contexts": ("folders", "folder_background"),
        "category": "open",
        "order": 60,
        "requires": (),
        "risk": "low",
        "icon": r"%SystemRoot%\system32\wsl.exe,-2",
        "keywords": ("wsl", "linux", "terminal", "shell"),
    },
    {
        "id": "vendor.warp",
        "label": "Warp",
        "command": f'"{WARP}" "Warp://action/new_tab?path={{TARGET}}"',
        "contexts": ("folders", "folder_background"),
        "category": "open",
        "order": 70,
        "requires": (WARP,),
        "risk": "low",
        "icon": f"{WARP},0",
        "keywords": ("warp", "terminal", "shell"),
        "note": "Command copied from the existing Warp registration.",
    },
    {
        "id": "vendor.windirstat",
        "label": "WinDirStat",
        "command": f'"{WINDIRSTAT}" "{{TARGET}}"',
        "contexts": ("folders", "folder_background"),
        "category": "diagnostics",
        "order": 30,
        "requires": (WINDIRSTAT,),
        "risk": "low",
        "icon": f"{WINDIRSTAT},0",
        "keywords": ("disk", "usage", "sizes", "folder"),
        "note": "Command copied from the existing WinDirStat registration.",
    },
    {
        "id": "vendor.change-icon",
        "label": "Change Icon",
        "command": f'"{ECMENU}" /Admin /ChangeIcon "{{TARGET}}"',
        "contexts": ("folders",),
        "category": "edit",
        "order": 10,
        "requires": (ECMENU,),
        "risk": "medium",
        "elevates": True,
        "icon": r"%SystemRoot%\system32\imageres.dll,68",
        "keywords": ("icon", "folder", "customise", "customize"),
        "note": "Easy Context Menu's command; it elevates itself when it runs.",
    },
    {
        "id": "vendor.copy-text",
        "label": "Copy Text Contents",
        "command": f'"{ECMENU}" /CopyText "{{TARGET}}"',
        "contexts": ("files",),
        "category": "clipboard",
        "order": 70,
        "requires": (ECMENU,),
        "risk": "low",
        "icon": r"%SystemRoot%\system32\shell32.dll,70",
        "keywords": ("copy", "text", "clipboard", "contents"),
        "note": "Easy Context Menu's own command line, unchanged.",
    },
    # Easy Context Menu also installs its own "Tools" submenu in the folder-background
    # class (HKLM\...\Directory\Background\shell\Z002AAC). Two NAVIG menus already exist
    # there; a third is exactly the scattering this catalogue removes. Both commands are
    # folded in verbatim and the vendor root is hidden by the profile.
    {
        "id": "vendor.reduce-memory",
        "label": "Reduce Memory",
        "command": f'"{ECMENU}" /Admin /ReduceMemory',
        "contexts": ("folder_background",),
        "category": "diagnostics",
        "order": 60,
        "requires": (ECMENU,),
        "risk": "medium",
        "elevates": True,
        "icon": f"{ECMENU},24",
        "keywords": ("memory", "ram", "working set", "reduce", "free"),
        "note": "Folded from Easy Context Menu's own Tools menu; the same command, one menu less.",
    },
    {
        "id": "vendor.copy-ip",
        "label": "Copy IP",
        "command": f'"{ECMENU}" /CopyIP',
        "contexts": ("folder_background",),
        "category": "clipboard",
        "order": 65,
        "requires": (ECMENU,),
        "risk": "low",
        "icon": f"{ECMENU},30",
        "keywords": ("ip", "ipv4", "address", "network", "clipboard"),
        "note": "Folded from Easy Context Menu's own Tools menu; the same command, one menu less.",
    },
)

#: NAVIG's own commands that act on the clicked file or folder. `path` is validated
#: against the command manifest; `args` is appended verbatim. `{TARGET}` is filled
#: with the selection the way every other menu command is.
NAVIG_TOOLS: tuple[dict, ...] = (
    {
        "id": "navig.explore-open",
        "label": "Browse in NAVIG",
        "path": "navig explore open",
        "args": '"{TARGET}"',
        "contexts": ("folders", "folder_background"),
        "category": "open",
        "order": 90,
        "risk": "low",
        "icon": r"%SystemRoot%\system32\imageres.dll,20",
        "keywords": ("browse", "explore", "files", "gallery", "web"),
        "note": "Opens the folder in NAVIG's local file browser.",
    },
    {
        "id": "navig.explore-gallery",
        "label": "Build photo gallery",
        "path": "navig explore gallery",
        "args": '"{TARGET}"',
        "contexts": ("folders",),
        "category": "convert",
        "order": 60,
        "requires": (),
        "risk": "medium",
        "icon": r"%SystemRoot%\system32\imageres.dll,68",
        "keywords": ("gallery", "photos", "images", "html", "explore"),
        "note": "Writes a shareable offline gallery.html next to the folder.",
    },
    {
        "id": "navig.defender-scan",
        "label": "Scan with Defender",
        "path": "navig antivirus system",
        "args": '--path "{TARGET}"',
        "contexts": ("files", "folders"),
        "category": "diagnostics",
        "order": 50,
        "risk": "low",
        "icon": r"%SystemRoot%\system32\imageres.dll,1",
        "keywords": ("virus", "malware", "scan", "defender", "antivirus"),
        "note": "Windows Defender's on-demand scan, driven by `navig antivirus`.",
    },
    {
        "id": "navig.audio-speed",
        "label": "Speed up audio (1.5x)",
        "path": "navig audio speed",
        "args": '"{TARGET}" --rate 1.5',
        "contexts": ("files",),
        "category": "convert",
        "order": 70,
        "requires": ("ffmpeg.exe",),
        "risk": "medium",
        "icon": r"%SystemRoot%\system32\wmploc.dll,0",
        "keywords": ("audio", "speed", "tempo", "ffmpeg"),
        "note": "Writes a new file beside the source; the original is never touched.",
    },
    {
        "id": "navig.audio-slowed",
        "label": "Slow audio (0.85x)",
        "path": "navig audio slowed",
        "args": '"{TARGET}" --rate 0.85',
        "contexts": ("files",),
        "category": "convert",
        "order": 75,
        "requires": ("ffmpeg.exe",),
        "risk": "medium",
        "icon": r"%SystemRoot%\system32\wmploc.dll,0",
        "keywords": ("audio", "slowed", "speed", "reverb"),
        "note": "Writes a new file beside the source; the original is never touched.",
    },
    {
        "id": "navig.video-frames",
        "label": "Extract video frames",
        "path": "navig generate frames",
        "args": '"{TARGET}"',
        "contexts": ("files",),
        "category": "convert",
        "order": 80,
        "requires": ("ffmpeg.exe",),
        "risk": "medium",
        "icon": r"%SystemRoot%\system32\shell32.dll,325",
        "keywords": ("video", "frames", "screenshots", "ffmpeg", "keyframes"),
        "note": "Writes frames beside the video; the original is never touched.",
    },
)

#: Commands that run from a palette, not from a right-click: they take no selection
#: and print a result. The menu must not carry them (a console that closes instantly
#: is a broken menu item), but the same catalogue is what Anchor's palette reads.
PALETTE_TOOLS: tuple[dict, ...] = (
    {
        "id": "navig.system-info",
        "label": "System information",
        "path": "navig system info",
        "category": "diagnostics",
        "order": 90,
        "risk": "low",
        "keywords": ("system", "info", "cpu", "memory", "os"),
    },
    {
        "id": "navig.config-settings",
        "label": "Show NAVIG settings",
        "path": "navig config settings",
        "category": "tweaks",
        "order": 10,
        "risk": "low",
        "keywords": ("config", "settings", "mode", "confirmation"),
    },
    {
        "id": "navig.config-edit",
        "label": "Edit NAVIG configuration",
        "path": "navig config edit",
        "category": "tweaks",
        "order": 20,
        "risk": "low",
        "keywords": ("config", "edit", "yaml", "settings"),
    },
    {
        "id": "navig.plugin-list",
        "label": "List plugins",
        "path": "navig plugin list",
        "category": "tweaks",
        "order": 30,
        "risk": "low",
        "keywords": ("plugin", "plugins", "installed", "extensions"),
    },
    {
        "id": "navig.version",
        "label": "NAVIG version",
        "path": "navig version",
        "category": "tweaks",
        "order": 40,
        "risk": "low",
        "keywords": ("version", "build", "about"),
    },
)


class GenerationError(SystemExit):
    pass


def _sha256(path: Path) -> str:
    # Line endings normalised: the file is stored LF and checks out CRLF under
    # core.autocrlf, so a raw-byte hash made the catalogue read as stale on one OS or
    # the other once regen began enforcing it.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _commands_sha() -> str:
    """Hash what the catalogue READS from the command manifest, not the whole file.

    The catalogue uses a command's existence and its ``summary``, for the rows in
    ``NAVIG_TOOLS`` and ``PALETTE_TOOLS`` only. Hashing the raw file made the header
    change on every manifest regen (``generated_at``) and every unrelated command edit,
    so the committed catalogue read as stale on ``main`` with no row changed (measured
    2026-12-19: the hash line was the only diff).
    """
    commands = _load_commands()
    used = sorted({entry["path"] for entry in (*NAVIG_TOOLS, *PALETTE_TOOLS)})
    rows = [[path, str((commands.get(path) or {}).get("summary") or "")] for path in used]
    return hashlib.sha256(json.dumps(rows, ensure_ascii=False).encode("utf-8")).hexdigest()


def _load_commands() -> dict[str, dict]:
    payload = json.loads(COMMANDS_PATH.read_text(encoding="utf-8-sig"))
    return {str(command["path"]): command for command in payload["commands"]}


def _load_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8-sig"))


def _devtools_actions() -> set[str]:
    """The action names the deployed engine actually implements.

    Most actions are ``switch ($Command)`` cases; the compress actions are dispatched
    earlier through ``$CoalesceMap`` (so multi-select coalesces), so both places count.
    """
    text = DEVTOOLS_PATH.read_text(encoding="utf-8-sig")
    cases = set(re.findall(r"^\s*'([a-z0-9-]+)'\s*\{", text, flags=re.MULTILINE))
    aliases = set(re.findall(r"'([a-z0-9-]+)'\s*=", text, flags=re.MULTILINE))
    return cases | aliases


def _contexts_from_classes(classes: list[str]) -> tuple[str, ...]:
    mapping = {
        "*": "files",
        "Directory": "folders",
        "Directory\\Background": "folder_background",
        "Drive": "drives",
    }
    out: list[str] = []
    for name in classes:
        context = mapping.get(name)
        if context is None:
            raise GenerationError(f"manifest class {name!r} has no shell context")
        if context not in out:
            out.append(context)
    return tuple(out)


def _slug(tool_id: str) -> str:
    tail = tool_id.split(".", 1)[-1]
    return re.sub(r"[^a-z0-9]+", "-", tail.lower()).strip("-")


def _devtools_command(action: str, *, exec_path: str = "") -> str:
    if exec_path:
        return f'"{exec_path}" "{{TARGET}}"'
    return (
        f'"{PWSH}" -NoProfile -ExecutionPolicy Bypass -File "{DEVTOOLS}" '
        f'{action} --target "{{TARGET}}"'
    )


def _devtools_requires(action: str, meta: dict) -> tuple[str, ...]:
    # The engine itself is always required; `path_exists` treats %VAR% paths as
    # "cannot judge" rather than missing, so this never hides the whole menu on a
    # machine where LOCALAPPDATA resolves differently.
    return (PWSH, DEVTOOLS, *tuple(meta.get("requires") or ()))


def _manifest_tools(manifest: dict) -> list[dict]:
    known = _devtools_actions()
    tools: list[dict] = []
    for group in manifest.get("groups") or []:
        classes = group.get("classes") or []
        for item in group.get("items") or []:
            action = item.get("command") or ""
            exec_path = item.get("exec") or ""
            if action:
                meta = DEVTOOLS_ACTIONS.get(action)
                if meta is None:
                    raise GenerationError(
                        f"devtools action {action!r} (from the manifest) has no "
                        "DEVTOOLS_ACTIONS entry; add one to the generator"
                    )
                if action not in known and not exec_path:
                    raise GenerationError(
                        f"manifest references devtools action {action!r}, which the "
                        f"engine does not implement ({DEVTOOLS_PATH.name})"
                    )
                tool_id = f"devtools.{action}"
                tools.append(
                    {
                        "id": tool_id,
                        "label": meta.get("label") or item["label"],
                        "command": _devtools_command(action, exec_path=exec_path),
                        "contexts": _contexts_from_classes(classes),
                        "requires": _devtools_requires(action, meta),
                        "category": meta["category"],
                        "order": meta["order"],
                        "risk": meta.get("risk", "medium"),
                        "elevates": bool(meta.get("elevates")),
                        "icon": item.get("icon") or group.get("icon") or "",
                        "source": "devtools",
                        "note": meta.get("note", ""),
                        "keywords": tuple(meta.get("keywords") or ()),
                        "default": bool(meta.get("default", True)),
                    }
                )
            elif exec_path:
                # A direct executable (7-Zip's own file manager): the manifest carries no
                # devtools action, so match the item's label back to the action metadata
                # to keep the category, ordering and keywords of its siblings.
                label = item["label"]
                exec_name = next(
                    (
                        name
                        for name, meta in DEVTOOLS_ACTIONS.items()
                        if meta.get("label") == label
                    ),
                    _slug(label),
                )
                meta = DEVTOOLS_ACTIONS.get(exec_name, {})
                tools.append(
                    {
                        "id": f"devtools.{exec_name}",
                        "label": label,
                        "command": _devtools_command("", exec_path=exec_path),
                        "contexts": _contexts_from_classes(classes),
                        "requires": (exec_path,),
                        "category": meta.get("category", "open"),
                        "order": meta.get("order", 100),
                        "risk": meta.get("risk", "low"),
                        "elevates": False,
                        "icon": item.get("icon") or group.get("icon") or "",
                        "source": "devtools",
                        "note": meta.get("note", ""),
                        "keywords": tuple(meta.get("keywords") or ()),
                        "default": bool(meta.get("default", True)),
                    }
                )
            else:
                raise GenerationError(f"manifest item {item.get('key')!r} has no command or exec")
    return tools


def _validated_navig_tool(entry: dict, commands: dict[str, dict]) -> dict:
    path = entry["path"]
    command = commands.get(path)
    if command is None:
        raise GenerationError(
            f"{entry['id']}: `{path}` is not in {COMMANDS_PATH.name}. "
            "The command was renamed or removed; fix the row (or the manifest) first."
        )
    summary = str(command.get("summary") or "")
    args = entry.get("args", "")
    tools = entry.get("contexts", ())
    command_text = f"{{NAVIG}}{path[len('navig') :]}{(' ' + args) if args else ''}"
    return {
        "id": entry["id"],
        "label": entry["label"],
        "command": command_text,
        "contexts": tuple(tools),
        "requires": tuple(entry.get("requires") or ()),
        "category": entry["category"],
        "order": entry["order"],
        "risk": entry.get("risk", "medium"),
        "elevates": bool(entry.get("elevates")),
        "icon": entry.get("icon") or NAVIG_ICON,
        "source": "navig",
        "note": entry.get("note") or summary,
        "keywords": tuple(entry.get("keywords") or ()),
        "default": bool(entry.get("default", True)),
    }


def build() -> list[dict]:
    manifest = _load_manifest()
    commands = _load_commands()
    tools: list[dict] = []
    tools += _manifest_tools(manifest)
    for entry in DEVTOOLS_EXTRA:
        known = _devtools_actions()
        if entry["action"] not in known:
            raise GenerationError(f"{entry['id']}: devtools action {entry['action']!r} is gone")
        palette_only = bool(entry.get("palette_only"))
        tools.append(
            {
                "id": entry["id"],
                "label": entry["label"],
                "command": _devtools_command(entry["action"]),
                "contexts": () if palette_only else tuple(entry["contexts"]),
                "requires": _devtools_requires(entry["action"], entry),
                "category": entry["category"],
                "order": entry["order"],
                "risk": entry.get("risk", "medium"),
                "elevates": bool(entry.get("elevates")),
                "icon": entry.get("icon", ""),
                "source": "devtools",
                "note": entry.get("note", ""),
                "keywords": tuple(entry.get("keywords") or ()),
                "default": bool(entry.get("default", True)),
                "palette_only": palette_only,
            }
        )
    for entry in VENDOR_TOOLS:
        tools.append(
            {
                "id": entry["id"],
                "label": entry["label"],
                "command": entry.get("command", ""),
                "contexts": tuple(entry["contexts"]),
                "requires": tuple(entry.get("requires") or ()),
                "category": entry["category"],
                "order": entry["order"],
                "risk": entry.get("risk", "medium"),
                "elevates": bool(entry.get("elevates")),
                "icon": entry.get("icon", ""),
                "source": "vendor",
                "note": entry.get("note", ""),
                "keywords": tuple(entry.get("keywords") or ()),
                "default": bool(entry.get("default", True)),
                "reuse": entry.get("reuse", ""),
            }
        )
    for entry in NAVIG_TOOLS:
        tools.append(_validated_navig_tool(entry, commands))
    for entry in PALETTE_TOOLS:
        tool = _validated_navig_tool(entry, commands)
        tool["contexts"] = ()
        tool["requires"] = ()
        tool["palette_only"] = True
        tools.append(tool)

    seen: set[str] = set()
    for tool in tools:
        if tool["id"] in seen:
            raise GenerationError(f"duplicate tool id: {tool['id']}")
        seen.add(tool["id"])
        if tool["category"] not in dict(CATEGORIES):
            raise GenerationError(f"{tool['id']}: unknown category {tool['category']!r}")
        if tool["risk"] not in ("low", "medium", "high"):
            raise GenerationError(f"{tool['id']}: unknown risk {tool['risk']!r}")
        for context in tool["contexts"]:
            if context not in ("files", "folders", "folder_background"):
                raise GenerationError(f"{tool['id']}: unknown context {context!r}")
        if not tool.get("palette_only") and not tool["command"] and not tool.get("reuse"):
            raise GenerationError(f"{tool['id']}: menu tool without a command")
    return tools


def _quote(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def render(tools: list[dict]) -> str:
    by_category: dict[str, list[dict]] = {key: [] for key, _ in CATEGORIES}
    for tool in tools:
        by_category[tool["category"]].append(tool)
    for bucket in by_category.values():
        bucket.sort(key=lambda tool: (tool["order"], tool["id"]))

    manifest_sha = _sha256(MANIFEST_PATH)
    commands_sha = _commands_sha()
    lines: list[str] = []
    lines.append('"""The context-menu catalogue: every tool NAVIG can put in the menu.')
    lines.append("")
    lines.append("Generated by ``core/tools/gen_tool_catalog.py``. Do not edit by hand.")
    lines.append("")
    lines.append("Each row is a candidate: where it appears (``contexts``), what it needs")
    lines.append("(``requires``), how risky it is, and which ordering category it belongs to.")
    lines.append("The menu is one level; the category orders the keys, it is not a nested")
    lines.append("submenu. ``palette_only`` rows have no shell context and are surfaced by")
    lines.append("Anchor's palette instead of a right-click.")
    lines.append("")
    lines.append(f"Sources: {MANIFEST_PATH.relative_to(ROOT).as_posix()}")
    lines.append(f"         {COMMANDS_PATH.relative_to(ROOT).as_posix()}")
    lines.append(f"         sha256(manifest)={manifest_sha}")
    lines.append(f"         sha256(commands used)={commands_sha}")
    lines.append('"""')
    lines.append("")
    lines.append("from __future__ import annotations")
    lines.append("")
    lines.append("from dataclasses import dataclass")
    lines.append("from typing import Any")
    lines.append("")
    lines.append("CATALOG_VERSION = 1")
    lines.append("")
    lines.append("#: Order the menu is built in. Keys are prefixed with the rank, which is")
    lines.append("#: what keeps related actions adjacent inside the one flat submenu.")
    lines.append("CATEGORIES: tuple[tuple[str, str], ...] = (")
    for key, label in CATEGORIES:
        lines.append(f"    ({_quote(key)}, {_quote(label)}),")
    lines.append(")")
    lines.append("CATEGORY_LABELS: dict[str, str] = dict(CATEGORIES)")
    lines.append("")
    lines.append("")
    lines.append("@dataclass(frozen=True)")
    lines.append("class CatalogTool:")
    lines.append('    """One candidate tool: what it is, where it goes, what it needs."""')
    lines.append("")
    lines.append("    id: str")
    lines.append("    label: str")
    lines.append("    command: str")
    lines.append("    contexts: tuple[str, ...]")
    lines.append("    requires: tuple[str, ...]")
    lines.append("    category: str")
    lines.append("    order: int")
    lines.append('    risk: str = "medium"')
    lines.append("    elevates: bool = False")
    lines.append('    icon: str = ""')
    lines.append('    source: str = ""')
    lines.append('    note: str = ""')
    lines.append("    keywords: tuple[str, ...] = ()")
    lines.append('    reuse: str = ""')
    lines.append("    default: bool = True")
    lines.append("    palette_only: bool = False")
    lines.append("")
    lines.append("    @property")
    lines.append("    def slug(self) -> str:")
    lines.append('        """The item key inside its category submenu group."""')
    lines.append('        stem = self.id.split(".", 1)[-1]')
    lines.append(
        '        return "".join(ch if ch.isalnum() else "-" for ch in stem).strip("-").lower()'
    )
    lines.append("")
    lines.append("    @property")
    lines.append("    def registry_key(self) -> str:")
    lines.append(
        '        """``<rank>_<Category>_<order>_<slug>`` — sorts by category, then order."""'
    )
    lines.append("        rank = [key for key, _ in CATEGORIES].index(self.category) + 1")
    lines.append(
        '        return f"{rank:02d}_{CATEGORY_LABELS[self.category]}_{self.order:03d}_{self.slug}"'
    )
    lines.append("")
    lines.append("    def to_dict(self) -> dict[str, Any]:")
    lines.append("        return {")
    lines.append('            "id": self.id,')
    lines.append('            "label": self.label,')
    lines.append('            "command": self.command,')
    lines.append('            "contexts": list(self.contexts),')
    lines.append('            "requires": list(self.requires),')
    lines.append('            "category": self.category,')
    lines.append('            "category_label": CATEGORY_LABELS[self.category],')
    lines.append('            "order": self.order,')
    lines.append('            "risk": self.risk,')
    lines.append('            "elevates": self.elevates,')
    lines.append('            "icon": self.icon,')
    lines.append('            "source": self.source,')
    lines.append('            "note": self.note,')
    lines.append('            "keywords": list(self.keywords),')
    lines.append('            "reuse": self.reuse,')
    lines.append('            "default": self.default,')
    lines.append('            "palette_only": self.palette_only,')
    lines.append('            "registry_key": self.registry_key,')
    lines.append('            "needs_target": "{TARGET}" in self.command or bool(self.reuse),')
    lines.append("        }")
    lines.append("")
    lines.append("")
    lines.append("CATALOG: tuple[CatalogTool, ...] = (")
    for key, label in CATEGORIES:
        bucket = by_category[key]
        if not bucket:
            continue
        lines.append(f"    # --- {label} " + "-" * (66 - len(label)))
        for tool in bucket:
            fields = [
                f"id={_quote(tool['id'])}",
                f"label={_quote(tool['label'])}",
                f"command={_quote(tool['command'])}",
            ]
            contexts = ", ".join(_quote(c) for c in tool["contexts"])
            fields.append(f"contexts=({contexts}{',' if len(tool['contexts']) == 1 else ''})")
            requires = ", ".join(_quote(r) for r in tool["requires"])
            fields.append(f"requires=({requires}{',' if len(tool['requires']) == 1 else ''})")
            fields.append(f"category={_quote(tool['category'])}")
            fields.append(f"order={tool['order']}")
            fields.append(f"risk={_quote(tool['risk'])}")
            if tool.get("elevates"):
                fields.append("elevates=True")
            if tool.get("icon"):
                fields.append(f"icon={_quote(tool['icon'])}")
            if tool.get("source"):
                fields.append(f"source={_quote(tool['source'])}")
            if tool.get("note"):
                fields.append(f"note={_quote(tool['note'])}")
            if tool.get("keywords"):
                keywords = ", ".join(_quote(k) for k in tool["keywords"])
                fields.append(f"keywords=({keywords})")
            if tool.get("reuse"):
                fields.append(f"reuse={_quote(tool['reuse'])}")
            if not tool.get("default", True):
                fields.append("default=False")
            if tool.get("palette_only"):
                fields.append("palette_only=True")
            lines.append("    CatalogTool(")
            for field in fields:
                lines.append(f"        {field},")
            lines.append("    ),")
    lines.append(")")
    lines.append("")
    lines.append("")
    lines.append("BY_ID: dict[str, CatalogTool] = {tool.id: tool for tool in CATALOG}")
    lines.append("")
    lines.append("")
    lines.append("def get(tool_id: str) -> CatalogTool | None:")
    lines.append('    """Look a catalogue row up by its stable id."""')
    lines.append("    return BY_ID.get(tool_id)")
    lines.append("")
    lines.append("")
    lines.append("def by_category() -> dict[str, tuple[CatalogTool, ...]]:")
    lines.append('    """Catalogue rows grouped into the ordering categories, in rank order."""')
    lines.append("    grouped: dict[str, tuple[CatalogTool, ...]] = {}")
    lines.append("    for key, _label in CATEGORIES:")
    lines.append("        grouped[key] = tuple(tool for tool in CATALOG if tool.category == key)")
    lines.append("    return grouped")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check", action="store_true", help="fail if the committed catalogue is stale"
    )
    args = parser.parse_args(argv)
    rendered = render(build())
    current = CATALOG_PATH.read_text(encoding="utf-8") if CATALOG_PATH.is_file() else ""
    if args.check:
        if current != rendered:
            print(
                f"{CATALOG_PATH} is stale; run: py -3.13 tools/gen_tool_catalog.py", file=sys.stderr
            )
            return 1
        print(f"{CATALOG_PATH.name}: up to date")
        return 0
    if current == rendered:
        print(f"{CATALOG_PATH.name}: unchanged")
        return 0
    CATALOG_PATH.write_text(rendered, encoding="utf-8")
    print(f"{CATALOG_PATH.name}: wrote {rendered.count('CatalogTool(')} tools")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
