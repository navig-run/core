"""Which package manager a host has — asked once, answered by name.

``navig maintenance update-packages`` / ``clean-packages`` used to run Debian's
``apt-get`` against whatever host was active. On this repo's other two targets that is
not a degraded answer, it is a wrong one: a macOS host answers ``apt-get: command not
found`` and the task is reported as failed, and a Fedora/Docker host is told to install
apt. The table below names the managers NAVIG can actually drive, and :func:`detect`
asks the host which one it has.

Every entry is a plain command string because the commands run over SSH through
:class:`navig.remote.RemoteOperations`; nothing here executes anything.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

#: ``run(command) -> (returncode, stdout)`` — supplied by the caller (SSH or local).
Runner = Callable[[str], "tuple[int, str]"]


@dataclass(frozen=True)
class PackageManager:
    """One package manager's vocabulary, as the commands a host understands."""

    name: str
    platform: str
    update: str
    list_upgradable: str | None
    upgrade: str
    clean: str | None = None
    autoremove: str | None = None

    def describe(self) -> str:
        return f"{self.name} ({self.platform})"


APT = PackageManager(
    name="apt",
    platform="linux",
    update="sudo apt-get update",
    list_upgradable="apt list --upgradable 2>/dev/null | grep -v 'Listing'",
    upgrade="DEBIAN_FRONTEND=noninteractive sudo apt-get upgrade -y",
    clean="sudo apt-get clean",
    autoremove="sudo apt-get autoremove -y",
)

DNF = PackageManager(
    name="dnf",
    platform="linux",
    update="sudo dnf -y makecache",
    list_upgradable="dnf -q list --upgrades",
    upgrade="sudo dnf -y upgrade",
    clean="sudo dnf clean all",
    autoremove="sudo dnf -y autoremove",
)

PACMAN = PackageManager(
    name="pacman",
    platform="linux",
    update="sudo pacman -Sy --noconfirm",
    list_upgradable="pacman -Qu",
    upgrade="sudo pacman -Su --noconfirm",
    clean="sudo pacman -Sc --noconfirm",
    autoremove=None,  # pacman needs an explicit orphan list; not a safe default
)

ZYPPER = PackageManager(
    name="zypper",
    platform="linux",
    update="sudo zypper --non-interactive refresh",
    list_upgradable="zypper --non-interactive list-updates",
    upgrade="sudo zypper --non-interactive update",
    clean="sudo zypper clean --all",
    autoremove=None,
)

BREW = PackageManager(
    name="brew",
    platform="macos",
    update="brew update",
    list_upgradable="brew outdated",
    upgrade="brew upgrade",
    clean="brew cleanup",
    autoremove="brew autoremove",
)

WINGET = PackageManager(
    name="winget",
    platform="windows",
    update="winget source update",
    list_upgradable="winget upgrade --include-unknown",
    upgrade=(
        "winget upgrade --all --silent --accept-package-agreements --accept-source-agreements"
    ),
    clean=None,
    autoremove=None,
)

#: Probes run in order; the first that answers is the host's manager. ``apt-get`` is
#: first among the Linux ones because Debian/Ubuntu is the family this repo ships into
#: most, but every candidate is actually asked — the order only breaks ties.
_PROBES: dict[str, tuple[tuple[str, PackageManager], ...]] = {
    "linux": (
        ("apt-get", APT),
        ("dnf", DNF),
        ("pacman", PACMAN),
        ("zypper", ZYPPER),
    ),
    "wsl": (
        ("apt-get", APT),
        ("dnf", DNF),
        ("pacman", PACMAN),
        ("zypper", ZYPPER),
    ),
    "macos": (("brew", BREW),),
    "windows": (("winget", WINGET),),
}

#: What a host without any of them is told. Names what was looked for, because "no
#: supported package manager" without a list reads like a NAVIG bug.
_UNSUPPORTED = {
    "linux": "apt-get, dnf, pacman, zypper",
    "wsl": "apt-get, dnf, pacman, zypper",
    "macos": "brew (install it from https://brew.sh)",
    "windows": "winget (install App Installer from the Microsoft Store)",
}


def supported(platform: str) -> tuple[str, ...]:
    """Names of the managers NAVIG can drive on *platform*, in probe order."""
    return tuple(pm.name for _, pm in _PROBES.get(platform, ()))


def unsupported_reason(platform: str) -> str:
    """The sentence to print when :func:`detect` answers None."""
    wanted = _UNSUPPORTED.get(platform)
    if wanted is None:
        return (
            f"The host's operating system was not recognised as linux, macOS or Windows, "
            f"so NAVIG does not know which package manager to use."
        )
    return f"No supported package manager on this {platform} host — looked for {wanted}."


def detect(platform: str, run: Runner) -> PackageManager | None:
    """Ask the host for its manager: the first probe that resolves to a path wins.

    *run* executes one shell command and returns ``(returncode, stdout)``. A probe that
    cannot run at all (SSH failure, permission) is treated as "not present" rather than
    raising: the caller's answer is still "I do not know which manager this is", and
    :func:`unsupported_reason` says so.
    """
    # cmd.exe and PowerShell have no `command -v`; where.exe works in both.
    probe = "where.exe" if platform == "windows" else "command -v"
    for binary, manager in _PROBES.get(platform, ()):
        try:
            code, out = run(f"{probe} {binary}")
        except Exception:  # noqa: BLE001 — a failed probe is an absent manager
            return None
        if code == 0 and str(out).strip():
            return manager
    return None
