"""`core/install.sh` must persist PATH where the LOGIN shell reads it.

Measured on a stock macOS 14 account: the login shell is zsh, and a fresh home has neither
`.zshrc` nor `.bashrc`. The installer's PATH loop was

    for rc in .bashrc .zshrc .profile; do [ -f "$rc" ] || continue; … done

so on that machine it matched no file and persisted NOTHING: the install "succeeded",
`navig` worked in the installer's own shell, and the next terminal said "command not
found". The Python side (`navig/installer/modules/shell_integration.py`) already learned
this; the bash installer is a second copy of the same rule and had not.

These tests run the REAL functions out of `install.sh` in a bash subprocess with a throwaway
HOME, so they exercise the shell code rather than a paraphrase of it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
INSTALLER = REPO / "core" / "install.sh"

_START = "# ── Login shell"
_END = "# ── Install navig into the managed runtime"

pytestmark = pytest.mark.skipif(
    not Path("/bin/bash").exists(), reason="the installer is a bash script"
)


def _function_text() -> str:
    text = INSTALLER.read_text(encoding="utf-8")
    start = text.index(_START)
    end = text.index(_END)
    return text[start:end]


def _run(shell: str, home: Path, body: str) -> str:
    """Run `body` with the installer's PATH helpers defined, under `shell` and `home`."""
    script = f"""
set -euo pipefail
log_verbose() {{ :; }}
row_warn() {{ echo "WARN: $*" >&2; }}
_PATH_ADDED=""
{_function_text()}
{body}
"""
    proc = subprocess.run(
        ["/bin/bash", "-c", script],
        capture_output=True,
        text=True,
        env={"HOME": str(home), "SHELL": shell, "PATH": "/usr/bin:/bin"},
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _target(shell: str, home: Path) -> str:
    return _run(shell, home, 'printf "%s" "$(_navig_rc_target)"').strip()


def test_a_fresh_zsh_home_gets_a_zprofile(tmp_path):
    """The regression: no file existed, so nothing was written."""
    target = _target("/bin/zsh", tmp_path)
    assert Path(target).name == ".zprofile", target


def test_an_existing_zshrc_is_preferred_over_creating_a_zprofile(tmp_path):
    (tmp_path / ".zshrc").write_text("# mine\n", encoding="utf-8")
    assert Path(_target("/bin/zsh", tmp_path)).name == ".zshrc"


def test_bash_targets_the_login_file(tmp_path):
    assert Path(_target("/bin/bash", tmp_path)).name == ".bash_profile"


def test_fish_gets_its_own_config_not_a_posix_profile(tmp_path):
    """A fish shell does not read `.bashrc`; a fresh home has no fish config yet."""
    target = _target("/usr/bin/fish", tmp_path)
    assert target.endswith("/.config/fish/config.fish"), target


def test_an_unknown_shell_falls_back_to_profile(tmp_path):
    assert Path(_target("/bin/dash", tmp_path)).name == ".profile"


def test_fix_path_writes_an_export_line_and_the_navig_tag(tmp_path):
    _run("/bin/zsh", tmp_path, 'fix_path "/home/tester/.local/bin"')
    written = (tmp_path / ".zprofile").read_text(encoding="utf-8")
    assert 'export PATH="/home/tester/.local/bin:$PATH" # navig' in written


def test_fish_gets_fish_syntax(tmp_path):
    _run("/usr/bin/fish", tmp_path, 'fix_path "/home/tester/.local/bin"')
    written = (tmp_path / ".config" / "fish" / "config.fish").read_text(encoding="utf-8")
    assert 'fish_add_path "/home/tester/.local/bin" # navig' in written
    assert "export PATH=" not in written, "fish does not read POSIX PATH exports"


def test_fix_path_is_idempotent(tmp_path):
    body = 'fix_path "/home/tester/.local/bin"; fix_path "/home/tester/.local/bin"'
    _run("/bin/zsh", tmp_path, body)
    written = (tmp_path / ".zprofile").read_text(encoding="utf-8")
    assert written.count("# navig") == 1


def test_uninstall_strips_the_files_an_older_install_wrote(tmp_path):
    """A zsh user whose NAVIG predates this rule has its line in `.bashrc`."""
    legacy = tmp_path / ".bashrc"
    legacy.write_text('export PATH="/home/tester/.local/bin:$PATH" # navig\n', encoding="utf-8")
    out = _run(
        "/bin/zsh",
        tmp_path,
        'while IFS= read -r rc; do printf "%s\\n" "$rc"; done <<EOF\n'
        "$(_navig_rc_cleanup_files)\nEOF",
    )
    assert str(legacy) in out
    assert str(tmp_path / ".zprofile") in out


def test_the_written_line_carries_the_tag_uninstall_looks_for():
    """Both sides key on `# navig`; a different tag would leave the line behind forever."""
    text = INSTALLER.read_text(encoding="utf-8")
    assert "# navig\\n" in text
    assert "sed -i.bak '/# navig$/d'" in text.replace('\\"', '"')


def test_bash_with_a_login_file_still_updates_bashrc(tmp_path):
    """A new non-login terminal reads `.bashrc`, not the login file."""
    for name in (".bash_profile", ".bashrc"):
        (tmp_path / name).write_text("# mine\n", encoding="utf-8")
    body = 'fix_path "/home/tester/.local/bin"; fix_path "/home/tester/.local/bin"'
    _run("/bin/bash", tmp_path, body)
    for name in (".bash_profile", ".bashrc"):
        assert (tmp_path / name).read_text(encoding="utf-8").count("# navig") == 1, name


@pytest.mark.parametrize(
    ("shell", "login", "interactive"),
    [("/bin/bash", ".bash_profile", ".bashrc"), ("/bin/zsh", ".zprofile", ".zshrc")],
)
def test_the_interactive_rc_gets_the_line_too(tmp_path, shell, login, interactive):
    """A new non-login terminal reads only the interactive rc."""
    (tmp_path / login).write_text("# mine\n", encoding="utf-8")
    (tmp_path / interactive).write_text("# mine\n", encoding="utf-8")
    _run(shell, tmp_path, 'fix_path "/home/tester/.local/bin"')
    for name in (login, interactive):
        assert "# navig" in (tmp_path / name).read_text(encoding="utf-8"), name
