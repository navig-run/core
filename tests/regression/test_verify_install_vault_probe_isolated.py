"""The verify_install vault probe must never reach the caller's real vault.

``vault_dir()`` gives an inherited ``NAVIG_VAULT_DIR`` precedence over
``NAVIG_CONFIG_DIR``, so a probe that only moved the config dir wrote (and could
overwrite) a ``smoke`` credential in the developer's real vault.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_TOOL = Path(__file__).resolve().parents[2] / "tools" / "verify_install.py"


def _load():
    spec = importlib.util.spec_from_file_location("verify_install_under_test", _TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_probe_env_overrides_an_inherited_vault_dir(tmp_path: Path, monkeypatch) -> None:
    real = tmp_path / "real-vault"
    monkeypatch.setenv("NAVIG_VAULT_DIR", str(real))
    base = tmp_path / "throwaway"

    env = _load()._isolated_vault_env(str(base))

    assert env["NAVIG_CONFIG_DIR"] == str(base)
    assert Path(env["NAVIG_VAULT_DIR"]).parent == base
    assert env["NAVIG_VAULT_DIR"] != str(real)


def test_probe_fails_when_it_prints_ok_but_exits_non_zero() -> None:
    import subprocess

    mod = _load()
    ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="OK\n", stderr="")
    crashed = subprocess.CompletedProcess(args=[], returncode=1, stdout="OK\n", stderr="boom")
    bad = subprocess.CompletedProcess(args=[], returncode=0, stdout="BAD\n", stderr="")

    assert mod._round_trip_ok(ok) is True
    assert mod._round_trip_ok(crashed) is False
    assert mod._round_trip_ok(bad) is False
