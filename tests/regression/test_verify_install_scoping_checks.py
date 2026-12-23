"""verify_install's kill-scoping tripwires must fail when the scoping is gone.

They used to be substring checks on source: ``"config_dir" in getsource(_free_port)``
passed from the parameter name and docstring alone, and ``"kill_other_instances" in
getsource(bot_stop)`` passed whether or not ``config_dir=`` was passed. Each check is
pinned here against the real code (it passes) and against a mutant (it fails).
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path

_TOOL = Path(__file__).resolve().parents[2] / "tools" / "verify_install.py"


def _load():
    spec = importlib.util.spec_from_file_location("verify_install_scoping_under_test", _TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_call_check_needs_the_keyword_on_every_call() -> None:
    vi = _load()
    scoped = "def f():\n    kill_other_instances(P, config_dir=d)\n"
    unscoped = '''def f():
    """Routes through kill_other_instances with config_dir."""
    kill_other_instances(P)
'''
    mixed = scoped + "    mod.kill_other_instances(P)\n"
    assert vi._every_call_passes(scoped, "kill_other_instances", "config_dir")
    assert not vi._every_call_passes(unscoped, "kill_other_instances", "config_dir")
    assert not vi._every_call_passes(mixed, "kill_other_instances", "config_dir")
    assert not vi._every_call_passes("def f():\n    pass\n", "kill_other_instances", "config_dir")


def test_call_check_passes_on_the_real_call_sites() -> None:
    import navig.commands.gateway as gw

    vi = _load()
    for fn in (gw._supersede_other_gateways, gw.bot_stop):
        assert vi._every_call_passes(inspect.getsource(fn), "kill_other_instances", "config_dir")


def test_free_port_check_exercises_the_scoping(tmp_path: Path) -> None:
    import navig.commands.gateway as gw
    from navig.platform import paths

    vi = _load()
    assert vi._free_port_is_scoped(gw._free_port, paths.config_dir().resolve())

    def unscoped(port, *, holders_reader, config_dir_reader, cmdline_reader, killer):
        for pid in holders_reader(port):  # a docstring may say config_dir; this ignores it
            killer(pid)

    assert not vi._free_port_is_scoped(unscoped, tmp_path)


def test_orphan_sweep_check_exercises_the_scoping(tmp_path: Path) -> None:
    from navig.daemon.supervisor import NavigDaemon

    vi = _load()
    assert vi._orphan_sweep_is_scoped(NavigDaemon._kill_orphan_daemons, tmp_path.resolve())

    def unscoped(*, config_dir, config_dir_reader, pids, killer, keep):
        for pid in pids:
            killer(pid)

    assert not vi._orphan_sweep_is_scoped(unscoped, tmp_path.resolve())
