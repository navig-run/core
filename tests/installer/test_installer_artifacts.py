from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def test_installer_harness_files_exist() -> None:
    root = _repo_root()
    installer_dir = root / "tests" / "installer"

    assert (installer_dir / "install.Tests.ps1").is_file()
    assert (installer_dir / "install.bats").is_file()


def test_install_ps1_has_no_run_guard() -> None:
    source = (_repo_root() / "install.ps1").read_text(encoding="utf-8")
    assert "NAVIG_INSTALL_PS1_NO_RUN" in source
    # The guarded block may hold more than the call (exit-code handling), so match the
    # guard and require `Main` to be invoked inside it.
    guarded = re.search(
        r'if \(\$env:NAVIG_INSTALL_PS1_NO_RUN -ne "1"\) \{(?P<body>.*?)^\}',
        source,
        re.DOTALL | re.MULTILINE,
    )
    assert guarded, "install.ps1 must run Main only when NAVIG_INSTALL_PS1_NO_RUN != 1"
    assert re.search(r"^\s*Main\s*$", guarded.group("body"), re.MULTILINE)


def test_windows_installer_supports_telegram_token_bootstrap() -> None:
    source = (_repo_root() / "installers" / "install_navig_windows.ps1").read_text(encoding="utf-8")
    assert "NAVIG_TELEGRAM_BOT_TOKEN" in source
    assert "TELEGRAM_BOT_TOKEN" in source
    assert "SetEnvironmentVariable(\"TELEGRAM_BOT_TOKEN\"" in source


def test_linux_installer_supports_telegram_token_bootstrap() -> None:
    source = (_repo_root() / "installers" / "install_navig_linux.sh").read_text(encoding="utf-8")
    assert "NAVIG_TELEGRAM_BOT_TOKEN" in source
    assert "TELEGRAM_BOT_TOKEN" in source
    assert "printf 'TELEGRAM_BOT_TOKEN=%s" in source


def test_instruction_install_commands_name_existing_scripts() -> None:
    """`core/scripts/` became `core/installers/`; the Windows line was left behind."""
    root = _repo_root()
    text = (root / ".github" / "instructions" / "navig.instructions.md").read_text(encoding="utf-8")
    scripts = re.findall(r"\.[\\/]((?:\w+[\\/])*install_navig_\w+\.(?:ps1|sh))", text)

    assert any(s.endswith("install_navig_windows.ps1") for s in scripts), scripts
    missing = [s for s in scripts if not (root / s.replace("\\", "/")).is_file()]
    assert not missing, missing
