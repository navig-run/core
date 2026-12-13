"""Fixtures for the context-menu manager tests.

Every test runs against :class:`~navig.contextmenu.registry.MemoryBackend`, never
the real registry: the suite has to pass on Linux CI, and a test that writes to the
developer's ``HKCU`` would be a change nobody approved. The fixtures below are a
small, realistic slice of a Windows machine — a native verb, a broken vendor verb,
a COM handler, a submenu, a duplicate pair and a packaged-style registration.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from navig.contextmenu.model import RegistryRef
from navig.contextmenu.registry import MemoryBackend
from navig.contextmenu.store import Store

CLASSES = "Software\\Classes"

#: An executable that exists on every platform, so "working command" is testable
#: without shipping a Windows binary.
ALIVE = sys.executable
DEAD = r"C:\definitely-not-here\missing.exe"


@pytest.fixture
def backend() -> MemoryBackend:
    """A seeded fake registry."""
    reg = MemoryBackend()

    def verb(path: str, values: dict, command: str = "", view: str = "64") -> None:
        ref = RegistryRef("HKLM", f"{CLASSES}\\{path}", view)
        for name, data in values.items():
            reg.set_value(ref, "" if name == "default" else name, "string", data)
        if command:
            reg.set_value(ref.child("command"), "", "string", command)

    # native folder verb driven by a shell delegate (no command subkey)
    verb("Directory\\shell\\pintohome", {"MUIVerb": "@shell32.dll,-51601", "CommandStateHandler": "{}"})
    # working third-party verbs
    verb("Directory\\shell\\VSCode", {"default": "Open with Code"}, f'"{ALIVE}" "%V"')
    verb("Directory\\shell\\WinDirStat", {"default": "WinDirStat"}, f'"{ALIVE}" "%1"')
    verb("Directory\\shell\\AnyCode", {"MUIVerb": "Open with Visual Studio"}, f'"{ALIVE}" "%1" source:Explorer')
    verb("Directory\\Background\\shell\\AnyCode", {"MUIVerb": "Open with Visual Studio"}, f'"{ALIVE}" "%V" source:ExplorerBackground')
    # broken vendor verbs (the point of the cleanup)
    verb("Directory\\shell\\git_gui", {"default": "Open Git &GUI here"}, f'"{DEAD}" "--working-dir" "%1"')
    verb("Directory\\Background\\shell\\git_gui", {"default": "Open Git &GUI here"}, f'"{DEAD}" "--working-dir" "%v."')
    verb("Directory\\shell\\git_shell", {"default": "Open Git Ba&sh here"}, f'"{DEAD}" "--cd=%1"')
    verb("Directory\\shell\\WarpTab", {"default": "Open Warp in new tab"}, f'"{ALIVE}" "Warp://action/new_tab?path=%1"')
    verb("Directory\\shell\\WarpWindow", {"default": "Open Warp in new window"}, f'"{ALIVE}" "Warp://action/new_window?path=%1"')
    verb("Directory\\shell\\AddToPlaylistVLC", {"default": "Add to VLC media player's Playlist"}, f'"{ALIVE}" --playlist-enqueue "%1"')
    verb("Directory\\shell\\PlayWithVLC", {"default": "Play with VLC media player"}, f'"{ALIVE}" --no-playlist-enqueue "%1"')
    # files
    verb("*\\shell\\Edit with Sublime Text", {"default": ""}, f'"{DEAD}" "%1"')
    verb("*\\shell\\Edit with Typora", {"default": "Edit with Typora"}, f'"{ALIVE}" "%1"')
    verb("*\\shell\\Z004AAO", {"MUIVerb": "Permanently Delete"}, f'"{ALIVE}" /PermanentlyDelete "%1"')
    verb("*\\shell\\Z001AAS", {"MUIVerb": "Copy Text Contents"}, f'"{ALIVE}" /CopyText "%1"')
    # the BleachBit exception: label rename only, vendor command kept
    verb("AllFilesystemObjects\\shell\\shred.bleachbit", {"default": "Shred with BleachBit"}, f'"{ALIVE}" --context-menu "%1"')
    # duplicate pair: same handler, dot-suffixed label
    for label in ("TeraCopy", "TeraCopy.Folder"):
        verb(
            f"AllFilesystemObjects\\shell\\{label}",
            {"default": label, "ExplorerCommandHandler": "{2386CB87-96FF-473D-A009-957E3BFE6F88}", "MUIVerb": label},
        )
    # NAVIG-owned submenu (manifest-installed)
    ref = RegistryRef("HKCU", f"{CLASSES}\\Directory\\shell\\ZCompress")
    reg.set_value(ref, "MUIVerb", "string", "Compress")
    reg.set_value(ref, "SubCommands", "string", "")
    child = ref.child("shell").child("01_eh")
    reg.set_value(child, "MUIVerb", "string", "Extract Here")
    # legacy COM handler, broken (missing DLL)
    handler = RegistryRef("HKLM", f"{CLASSES}\\Directory\\shellex\\ContextMenuHandlers\\BrokenExt")
    reg.set_value(handler, "", "string", "{11111111-2222-3333-4444-555555555555}")
    reg.set_value(
        RegistryRef("HKLM", f"{CLASSES}\\CLSID\\{{11111111-2222-3333-4444-555555555555}}\\InprocServer32"),
        "",
        "string",
        DEAD,
    )
    # a healthy COM handler
    good = RegistryRef("HKLM", f"{CLASSES}\\AllFilesystemObjects\\shellex\\ContextMenuHandlers\\GoodExt")
    reg.set_value(good, "", "string", "{66666666-2222-3333-4444-555555555555}")
    reg.set_value(
        RegistryRef("HKLM", f"{CLASSES}\\CLSID\\{{66666666-2222-3333-4444-555555555555}}\\InprocServer32"),
        "",
        "string",
        ALIVE,
    )
    # drive context with a duplicate TeraCopy pair
    verb("Drive\\shell\\WinDirStat", {"default": "WinDirStat"}, f'"{ALIVE}" "%1"')
    for label in ("TeraCopy", "TeraCopy.Folder"):
        verb(
            f"Drive\\shell\\{label}",
            {"default": label, "ExplorerCommandHandler": "{2386CB87-96FF-473D-A009-957E3BFE6F88}"},
        )
    return reg


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(root=tmp_path / "contextmenu")


def registry_image(reg: MemoryBackend) -> str:
    """The registration *values* of a fake registry, as a comparable string.

    Empty container keys are dropped: creating ``...\\NavigTools\\shell\\X`` creates
    intermediates, and whether the hive keeps an empty ``Software`` container is not
    part of "the registrations are restored". What must match is every value.

    Exposed as the ``image`` fixture rather than imported by the tests: a test module
    that imports this file directly is a dependency no selection mechanism keys on
    (editing it would run those tests in no tier), which `quality/test_outside_file_edges_are_wired`
    rightly refuses.
    """
    out: dict[str, dict[str, dict]] = {}
    for hive_view, keys in reg.dump().items():
        for path, values in keys.items():
            if values:
                out.setdefault(hive_view, {})[path] = values
    return json.dumps(out, sort_keys=True)


@pytest.fixture
def image():
    """A callable comparing a fake registry's values — ``image(backend)``."""
    return registry_image
