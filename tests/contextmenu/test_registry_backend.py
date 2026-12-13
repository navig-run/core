"""Backend-level tests: the bits of `winreg` behaviour worth pinning.

The registry access layer is where a wrong constant silently changes what a rollback
leaves behind, so the argument shapes are asserted against a recording stub — no real
registry is touched.
"""

from __future__ import annotations

import pytest

from navig.contextmenu.model import RegistryRef
from navig.contextmenu.registry import MemoryBackend, WinRegBackend, split_command, thaw


class _Handle:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RecordingWinReg:
    """A stub standing in for the `winreg` module."""

    HKEY_CURRENT_USER = "HKCU-handle"
    HKEY_LOCAL_MACHINE = "HKLM-handle"
    KEY_READ = 0x20019
    KEY_SET_VALUE = 0x0002
    KEY_ALL_ACCESS = 0xF003F
    KEY_WOW64_64KEY = 0x0100
    KEY_WOW64_32KEY = 0x0200
    REG_SZ = 1
    REG_EXPAND_SZ = 2
    REG_DWORD = 4
    REG_QWORD = 11
    REG_BINARY = 3
    REG_MULTI_SZ = 7

    def __init__(self, *, key_present: bool = False) -> None:
        self.calls: list[tuple] = []
        self.fail_delete_ex = False
        self.key_present = key_present

    def DeleteKeyEx(self, hive, path, view, reserved):  # noqa: N802, ANN001
        self.calls.append(("DeleteKeyEx", hive, path, view, reserved))
        if self.fail_delete_ex:
            raise OSError("ERROR_INVALID_PARAMETER")

    def DeleteKey(self, hive, path):  # noqa: N802, ANN001
        self.calls.append(("DeleteKey", hive, path))

    def OpenKey(self, hive, path, reserved, access):  # noqa: N802, ANN001
        if not self.key_present:
            raise FileNotFoundError(path)
        return _Handle()


def backend_with(stub) -> WinRegBackend:
    backend = WinRegBackend.__new__(WinRegBackend)  # skip __init__ (needs real winreg)
    backend._wr = stub
    backend._hives = {"HKCU": stub.HKEY_CURRENT_USER, "HKLM": stub.HKEY_LOCAL_MACHINE}
    backend._views = {"64": stub.KEY_WOW64_64KEY, "32": stub.KEY_WOW64_32KEY}
    backend._kinds = {}
    backend._kinds_rev = {}
    return backend


def test_delete_key_passes_the_view_flag_not_an_access_mask():
    stub = RecordingWinReg()
    backend_with(stub).delete_key(RegistryRef("HKCU", "Software\\Classes\\X", "64"))
    assert stub.calls == [("DeleteKeyEx", "HKCU-handle", "Software\\Classes\\X", stub.KEY_WOW64_64KEY, 0)]


def test_delete_key_falls_back_when_deletekeyex_refuses():
    stub = RecordingWinReg(key_present=True)
    stub.fail_delete_ex = True
    backend_with(stub).delete_key(RegistryRef("HKCU", "Software\\Classes\\X", "32"))
    assert [call[0] for call in stub.calls] == ["DeleteKeyEx", "DeleteKey"]


def test_delete_key_ignores_an_absent_key():
    stub = RecordingWinReg()
    backend_with(stub).delete_key(RegistryRef("HKCU", "Software\\Classes\\Gone", "64"))
    assert stub.calls[0][0] == "DeleteKeyEx"


def test_memory_backend_refuses_to_delete_a_key_with_subkeys():
    reg = MemoryBackend()
    parent = RegistryRef("HKCU", "Software\\Classes\\A", "64")
    reg.create_key(parent)
    reg.create_key(parent.child("B"))
    with pytest.raises(OSError):
        reg.delete_key(parent)
    reg.delete_key(parent.child("B"))
    reg.delete_key(parent)
    assert not reg.key_exists(parent)


def test_memory_backend_is_idempotent():
    reg = MemoryBackend()
    ref = RegistryRef("HKCU", "Software\\Classes\\X", "64")
    reg.set_value(ref, "LegacyDisable", "string", "")
    reg.set_value(ref, "LegacyDisable", "string", "")
    assert len(reg.list_values(ref)) == 1
    reg.delete_value(ref, "LegacyDisable")
    reg.delete_value(ref, "LegacyDisable")
    assert reg.list_values(ref) == {}


def test_thaw_roundtrips_bytes():
    assert thaw({"__bytes__": "0aff"}) == b"\x0a\xff"
    assert thaw("plain") == "plain"


def test_split_command_handles_unquoted_paths_with_spaces():
    # the executable is unquoted, which is why `command_executable` rejoins prefixes
    assert split_command(r'C:\Program Files\App\app.exe "%1"') == [
        r"C:\Program",
        r"Files\App\app.exe",
        "%1",
    ]
