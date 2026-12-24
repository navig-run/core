"""Registry access for the context-menu manager.

Two backends implement one small protocol:

* :class:`WinRegBackend` — the real thing, via ``winreg``.
* :class:`MemoryBackend` — an in-memory registry used by the test suite so the
  inventory, the planner and the rollback path are testable on Linux CI, where
  ``winreg`` does not exist and no registry may be touched.

The protocol is deliberately *narrow*: enumerate, read a value, write a value,
delete a value, create/delete a key. Nothing here can run a shell, delete a
tree the caller did not name, or touch key permissions. The transaction layer is
the only writer, and it only ever emits these calls.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Any, Protocol, runtime_checkable

from navig.contextmenu.model import RegistryRef, ValueState

#: Friendly name → ``winreg`` type constant. Kept as names, not ints, so a stored
#: transaction stays readable and portable across Python builds.
KIND_NAMES = ("string", "expand_string", "dword", "qword", "binary", "multi_string")

#: ``Software\\Classes`` is where shell verbs live; used to spot shadowing.
CLASSES_ROOT = "Software\\Classes"


def _winreg():  # noqa: ANN202 — returns the module or None
    if sys.platform != "win32":
        return None
    try:
        import winreg  # noqa: PLC0415
    except ImportError:
        # A non-Windows host (or a test simulating `sys.platform == "win32"`) has no
        # winreg module; treat it as "no registry" so the caller falls back instead
        # of raising on import.
        return None

    return winreg


@runtime_checkable
class RegistryBackend(Protocol):
    """The only operations the manager needs from a registry."""

    def key_exists(self, ref: RegistryRef) -> bool: ...

    def list_subkeys(self, ref: RegistryRef) -> list[str]: ...

    def list_values(self, ref: RegistryRef) -> dict[str, ValueState]: ...

    def get_value(self, ref: RegistryRef, name: str = "") -> ValueState: ...

    def set_value(self, ref: RegistryRef, name: str, kind: str, data: Any) -> None: ...

    def delete_value(self, ref: RegistryRef, name: str) -> None: ...

    def create_key(self, ref: RegistryRef) -> None: ...

    def delete_key(self, ref: RegistryRef) -> None: ...


# ─── Command / path helpers (backend independent) ────────────────────────────

_ENV_RE = re.compile(r"%([A-Za-z_][A-Za-z0-9_().]*?)%")


def expand_env(text: str) -> str:
    """Expand ``%VAR%`` without touching the process environment.

    ``os.path.expandvars`` leaves unknown variables untouched on Windows, which is
    what we want: an unresolvable token is evidence to report, not something to
    silently blank out.
    """
    if not text:
        return ""

    def _sub(match: re.Match[str]) -> str:
        name = match.group(1)
        return os.environ.get(name, match.group(0))

    return _ENV_RE.sub(_sub, text)


def split_command(command: str) -> list[str]:
    """Split a shell command line into argv, honouring double quotes.

    Explorer command strings are not arbitrary shell: they are an executable plus
    arguments with ``"%1"`` placeholders. A minimal splitter is enough and avoids
    handing the string to a shell just to look at it.
    """
    out: list[str] = []
    buf: list[str] = []
    in_quotes = False
    for ch in command or "":
        if ch == '"':
            in_quotes = not in_quotes
            continue
        if ch.isspace() and not in_quotes:
            if buf:
                out.append("".join(buf))
                buf = []
            continue
        buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def _best_executable(tokens: list[str]) -> str:
    """Reassemble an *unquoted* path that contains spaces.

    ``C:\\Program Files\\Sublime Text\\sublime_text.exe "%1"`` has no quotes around the
    executable, so a naive split yields ``C:\\Program`` and the diagnosis blames a
    file that never existed. Joining prefixes until one names a real file recovers
    the truth, and reporting the join that ends in an extension keeps the message
    honest even when the file is genuinely gone.
    """
    if not tokens:
        return ""
    for count in range(1, min(len(tokens), 5) + 1):
        candidate = " ".join(tokens[:count])
        if os.path.isfile(candidate):
            return candidate
    for count in range(len(tokens), 0, -1):
        candidate = " ".join(tokens[:count])
        if candidate.lower().endswith((".exe", ".dll", ".com", ".bat", ".cmd")):
            return candidate
    return tokens[0]


def command_executable(command: str) -> str:
    """The executable a verb command actually launches, or ``""``.

    A ``wscript.exe`` launcher carries its real target as an argument, so the
    second token is consulted for the common script hosts. Returning the launcher
    instead would report ``wscript.exe`` as "present" for a manifest whose script
    is gone — the exact broken registration this tool is supposed to find.
    """
    parts = split_command(expand_env(command))
    if not parts:
        return ""
    first = _best_executable(parts)
    base = os.path.basename(first).lower()
    if base in {"wscript.exe", "cscript.exe", "rundll32.exe", "cmd.exe", "powershell.exe", "pwsh.exe"}:
        for candidate in parts[1:]:
            if candidate.startswith("-") or candidate.startswith("/"):
                continue
            if candidate.lower().endswith((".ps1", ".vbs", ".bat", ".cmd", ".exe", ".dll")):
                return candidate
        if base in {"rundll32.exe"} and len(parts) > 1:
            return parts[1].split(",")[0]
    return first


def resolve_indirect_string(text: str) -> str:
    """Resolve an MUI reference like ``@shell32.dll,-8506`` to its display text.

    Windows stores most native verb labels as resource references. Without
    resolving them the inventory would show ``@shell32.dll,-8506`` as a name — and a
    policy written against "Open Command Prompt Here" would match nothing. This uses
    ``SHLoadIndirectString``, the documented resolver, which reads the resource
    without running the module (it is loaded as data, not as code).
    """
    if not text or not text.startswith("@") or sys.platform != "win32":
        return ""
    try:
        import ctypes  # noqa: PLC0415
        from ctypes import wintypes  # noqa: PLC0415

        shlwapi = ctypes.WinDLL("shlwapi", use_last_error=True)
        resolver = shlwapi.SHLoadIndirectString
        resolver.argtypes = [
            wintypes.LPCWSTR,
            wintypes.LPWSTR,
            wintypes.UINT,
            ctypes.c_void_p,
        ]
        resolver.restype = ctypes.c_long
        buffer = ctypes.create_unicode_buffer(512)
        if resolver(text, buffer, 512, None) == 0:
            return buffer.value
    except Exception:  # noqa: BLE001 — a display name is never worth failing an audit
        return ""
    return ""


def path_exists(path: str) -> bool | None:
    """``True``/``False`` for a concrete path, ``None`` when it cannot be judged.

    ``None`` is not a failure: an MUI reference (``@shell32.dll,-8506``) or a bare
    command name (``cmd.exe``) is resolved by the shell, not by us, and calling
    either "missing" would be a fabricated diagnostic.
    """
    if not path:
        return None
    if path.startswith("@") or path.startswith("-"):
        return None
    if "%" in path:
        return None
    has_sep = "\\" in path or "/" in path
    if not has_sep and not path.lower().endswith((".exe", ".dll", ".ps1", ".vbs")):
        return None
    if not has_sep:
        # A bare executable name: the shell resolves it on PATH.
        for ext in ("", ".exe"):
            if _on_path(path + ext if not path.lower().endswith(".exe") else path):
                return True
        return False
    return os.path.isfile(os.path.normpath(path))


def _on_path(name: str) -> bool:
    for entry in (os.environ.get("PATH") or "").split(os.pathsep):
        if entry and os.path.isfile(os.path.join(entry, name)):
            return True
    return False


# ─── The real backend ────────────────────────────────────────────────────────


class WinRegBackend:
    """``winreg``-backed backend. Windows only; every call is a single operation."""

    def __init__(self) -> None:
        wr = _winreg()
        if wr is None:
            raise RuntimeError("the Windows registry is only available on Windows")
        self._wr = wr
        self._hives = {"HKCU": wr.HKEY_CURRENT_USER, "HKLM": wr.HKEY_LOCAL_MACHINE}
        self._views = {"64": wr.KEY_WOW64_64KEY, "32": wr.KEY_WOW64_32KEY}
        self._kinds = {
            "string": wr.REG_SZ,
            "expand_string": wr.REG_EXPAND_SZ,
            "dword": wr.REG_DWORD,
            "qword": wr.REG_QWORD,
            "binary": wr.REG_BINARY,
            "multi_string": wr.REG_MULTI_SZ,
        }
        self._kinds_rev = {v: k for k, v in self._kinds.items()}

    # -- internals ---------------------------------------------------------

    def _open(self, ref: RegistryRef, access: int):  # noqa: ANN202
        wr = self._wr
        hive = self._hives.get(ref.hive.upper())
        if hive is None:
            raise ValueError(f"unsupported hive: {ref.hive}")
        return wr.OpenKey(hive, ref.path, 0, access | self._views.get(ref.view, 0))

    def _create(self, ref: RegistryRef):  # noqa: ANN202
        wr = self._wr
        hive = self._hives.get(ref.hive.upper())
        if hive is None:
            raise ValueError(f"unsupported hive: {ref.hive}")
        return wr.CreateKeyEx(hive, ref.path, 0, wr.KEY_ALL_ACCESS | self._views.get(ref.view, 0))

    def _kind_name(self, kind: int) -> str:
        return self._kinds_rev.get(kind, "string")

    # -- protocol ----------------------------------------------------------

    def key_exists(self, ref: RegistryRef) -> bool:
        try:
            with self._open(ref, self._wr.KEY_READ):
                return True
        except OSError:
            return False

    def list_subkeys(self, ref: RegistryRef) -> list[str]:
        try:
            handle = self._open(ref, self._wr.KEY_READ)
        except OSError:
            return []
        out: list[str] = []
        with handle:
            index = 0
            while True:
                try:
                    out.append(self._wr.EnumKey(handle, index))
                except OSError:
                    break
                index += 1
        return out

    def list_values(self, ref: RegistryRef) -> dict[str, ValueState]:
        try:
            handle = self._open(ref, self._wr.KEY_READ)
        except OSError:
            return {}
        out: dict[str, ValueState] = {}
        with handle:
            index = 0
            while True:
                try:
                    name, data, kind = self._wr.EnumValue(handle, index)
                except OSError:
                    break
                out[name or ""] = ValueState(
                    exists=True, kind=self._kind_name(kind), data=_jsonable(data)
                )
                index += 1
        return out

    def get_value(self, ref: RegistryRef, name: str = "") -> ValueState:
        try:
            handle = self._open(ref, self._wr.KEY_READ)
        except OSError:
            return ValueState.absent()
        with handle:
            try:
                data, kind = self._wr.QueryValueEx(handle, name)
            except OSError:
                return ValueState.absent()
        return ValueState(exists=True, kind=self._kind_name(kind), data=_jsonable(data))

    def set_value(self, ref: RegistryRef, name: str, kind: str, data: Any) -> None:
        wr = self._wr
        if kind not in self._kinds:
            raise ValueError(f"unsupported value kind: {kind}")
        with self._create(ref) as handle:
            wr.SetValueEx(handle, name, 0, self._kinds[kind], data)

    def delete_value(self, ref: RegistryRef, name: str) -> None:
        try:
            with self._open(ref, self._wr.KEY_SET_VALUE) as handle:
                self._wr.DeleteValue(handle, name)
        except FileNotFoundError:
            return  # already absent — delete is idempotent by contract
        except OSError:
            if self.key_exists(ref):
                raise

    def create_key(self, ref: RegistryRef) -> None:
        with self._create(ref):
            pass

    def delete_key(self, ref: RegistryRef) -> None:
        """Delete one key (never its subtree, never a protected permission).

        ``DeleteKeyEx``'s third argument is the *WOW64 view flag*, not a generic
        access mask: passing ``KEY_ALL_ACCESS`` there fails with
        ``ERROR_INVALID_PARAMETER``, and because the caller treats a failed prune as
        "leave it, it is harmless", an empty override key then survived every
        rollback. Only the view is passed, and a refusal (key has subkeys) falls
        through to ``DeleteKey`` for the non-redirected case.
        """
        wr = self._wr
        hive = self._hives.get(ref.hive.upper())
        if hive is None:
            raise ValueError(f"unsupported hive: {ref.hive}")
        view = self._views.get(ref.view, 0)
        try:
            wr.DeleteKeyEx(hive, ref.path, view, 0)
            return
        except FileNotFoundError:
            return
        except OSError:
            if not self.key_exists(ref):
                return
        try:
            wr.DeleteKey(hive, ref.path)
        except FileNotFoundError:
            return
        except OSError:
            if not self.key_exists(ref):
                return
            raise


def _jsonable(data: Any) -> Any:
    """Registry data that survives a JSON round-trip (bytes → hex)."""
    if isinstance(data, bytes):
        return {"__bytes__": data.hex()}
    if isinstance(data, list):
        return list(data)
    return data


def thaw(data: Any) -> Any:
    """Inverse of :func:`_jsonable` for the one wrapped type."""
    if isinstance(data, dict) and "__bytes__" in data:
        return bytes.fromhex(str(data["__bytes__"]))
    return data


# ─── Test backend ────────────────────────────────────────────────────────────


class MemoryBackend:
    """A hierarchical in-memory registry with per-view isolation.

    Mirrors the real backend's idempotency (deleting an absent value is a no-op)
    and its refusal to delete a key that still has subkeys, so a rollback test
    exercises the same invariants the live registry enforces.
    """

    def __init__(self) -> None:
        # (hive, view) → {path: {name: ValueState}}
        self._keys: dict[tuple[str, str], dict[str, dict[str, ValueState]]] = {}

    def _space(self, ref: RegistryRef) -> dict[str, dict[str, ValueState]]:
        return self._keys.setdefault((ref.hive.upper(), ref.view), {})

    def key_exists(self, ref: RegistryRef) -> bool:
        return ref.path in self._space(ref)

    def list_subkeys(self, ref: RegistryRef) -> list[str]:
        space = self._space(ref)
        prefix = ref.path + "\\"
        out = {
            path[len(prefix) :].split("\\", 1)[0]
            for path in space
            if path.startswith(prefix)
        }
        return sorted(out)

    def list_values(self, ref: RegistryRef) -> dict[str, ValueState]:
        return dict(self._space(ref).get(ref.path, {}))

    def get_value(self, ref: RegistryRef, name: str = "") -> ValueState:
        return self._space(ref).get(ref.path, {}).get(name, ValueState.absent())

    def set_value(self, ref: RegistryRef, name: str, kind: str, data: Any) -> None:
        if kind not in KIND_NAMES:
            raise ValueError(f"unsupported value kind: {kind}")
        self.create_key(ref)
        self._space(ref)[ref.path][name] = ValueState(exists=True, kind=kind, data=data)

    def delete_value(self, ref: RegistryRef, name: str) -> None:
        self._space(ref).get(ref.path, {}).pop(name, None)

    def create_key(self, ref: RegistryRef) -> None:
        space = self._space(ref)
        parts = ref.path.split("\\")
        for index in range(1, len(parts) + 1):
            space.setdefault("\\".join(parts[:index]), {})

    def delete_key(self, ref: RegistryRef) -> None:
        space = self._space(ref)
        prefix = ref.path + "\\"
        live = [p for p in space if p.startswith(prefix) and p != ref.path]
        if live:
            raise OSError(f"key has subkeys: {ref.display}")
        space.pop(ref.path, None)

    # -- test helpers ------------------------------------------------------

    def seed(self, name: str, value: Any, ref: RegistryRef, kind: str = "string") -> None:
        """Create a value in the fake registry (test setup only)."""
        self.set_value(ref, name, kind, value)

    def dump(self) -> dict[str, Any]:
        return {
            f"{hive}|{view}": {path: {n: v.to_dict() for n, v in vals.items()} for path, vals in keys.items()}
            for (hive, view), keys in self._keys.items()
        }


def default_backend() -> RegistryBackend:
    """The backend for this platform (real on Windows, in-memory elsewhere).

    Non-Windows callers get the memory backend so that ``--json`` audits and the
    test suite behave predictably instead of raising on import.
    """
    if sys.platform == "win32" and _winreg() is not None:
        return WinRegBackend()
    return MemoryBackend()
