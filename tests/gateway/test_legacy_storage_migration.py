"""The gateway's storage default moved — state left in the old location must follow, ONCE.

``GatewayConfig`` used to resolve ``storage_dir`` to a literal ``~/.navig``. It now
resolves it to ``config_dir()``, so an existing install that sets ``NAVIG_CONFIG_DIR``
(and names no ``gateway.storage_dir``) silently changed location on upgrade: the
sessions, pending ``events.json``, ``task_queue.json`` and mesh peers are still under
``~/.nigr`` while the gateway starts empty somewhere else.

The migration that closes that is the most dangerous shape of fix in this file's
module, because the ``storage_dir`` default was ALSO changed to stop reading the
operator's real ``~/.nigr`` from a constructor (measured: 22 real-home reads in one
suite run). So the guards get their own assertions against the REAL
``_migration_target_is_real`` — no scratch directory a test can create passes it, so
the copy paths run with the guard called aside and documented as such.
"""

from __future__ import annotations

import json
import shutil
import tempfile
import types
from pathlib import Path

import pytest

from navig.gateway import server as gw_server

#: The review's four names — and no more. memory.db / workspace carry the
#: operator's private memory and are asserted NOT to travel.
LEGACY_FILES = ("events.json", "task_queue.json", "mesh_peers.json")
OUT_OF_SCOPE = ("memory.db", "workspace")


def _legacy_tree(root: Path) -> Path:
    legacy = root / "legacy-home" / ".navig"
    (legacy / "sessions").mkdir(parents=True)
    (legacy / "events.json").write_text(
        json.dumps(
            {
                "counter": 7,
                "pending": [
                    {
                        "id": "evt_migrated_1",
                        "event_type": "daemon.started",
                        "payload": {"ok": True},
                        "priority": "NORMAL",
                        "timestamp": "2026-10-26T10:00:00",
                        "processed": False,
                        "error": None,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (legacy / "task_queue.json").write_text('{"queue": [], "completed": []}', encoding="utf-8")
    (legacy / "mesh_peers.json").write_text('{"peers": {}}', encoding="utf-8")
    (legacy / "sessions" / "chat_greet.json").write_text(
        json.dumps({"session_key": "chat:greet"}), encoding="utf-8"
    )
    # Private, out of scope, must NOT be copied.
    (legacy / "memory.db").write_bytes(b"sqlite-bytes")
    (legacy / "workspace").mkdir()
    (legacy / "workspace" / "goals.json").write_text("[]", encoding="utf-8")
    return legacy


def _target(root: Path, *, config_yaml: bool = True) -> Path:
    target = root / "moved-config"
    target.mkdir(parents=True, exist_ok=True)
    if config_yaml:
        (target / "config.yaml").write_text("gateway: {}\n", encoding="utf-8")
    return target


def _cfg(target: Path, *, defaulted: bool = True) -> types.SimpleNamespace:
    return types.SimpleNamespace(storage_dir=target, storage_dir_defaulted=defaulted)


@pytest.fixture
def real_install(tmp_path: Path, monkeypatch) -> Path:
    """Treat a scratch directory as an install's config dir.

    No directory a test can create passes the real guards — the OS temp is refused
    as temp, and this repo's pytest basetemp sits inside a checkout — so the copy
    paths call the guard aside here. Every guard is pinned on its own, against the
    REAL ``_migration_target_is_real``, in the refusal tests below.
    """
    monkeypatch.setattr(gw_server, "_migration_target_is_real", lambda _p: True)
    return tmp_path


@pytest.fixture
def not_in_a_checkout(tmp_path: Path, monkeypatch) -> Path:
    """Neutralise ONLY the temp-dir guard, so the `.git` guard is what decides."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(elsewhere))
    return tmp_path


# ── the guards: refuse BEFORE reading the operator's home ──────────────────────


def test_a_temp_config_dir_is_refused_and_home_is_never_resolved(monkeypatch) -> None:
    """The exact hazard the default switch introduced: a test's isolated config
    dir would otherwise pull the operator's live sessions into it.

    The target is built with ``tempfile.mkdtemp`` so it IS under the real
    ``gettempdir`` — ``tmp_path`` in this repo sits inside the checkout and would
    be refused by the ``.git`` guard instead, proving the wrong thing.
    """
    scratch = Path(tempfile.mkdtemp(prefix="navig-legacy-migration-"))
    try:
        target = _target(scratch)
        assert Path(tempfile.gettempdir()).resolve() in target.resolve().parents

        reads: list[int] = []
        monkeypatch.setattr(
            gw_server, "_legacy_gateway_storage", lambda: reads.append(1) or scratch / "x"
        )
        assert gw_server._migration_target_is_real(target) is False
        assert gw_server._migrate_legacy_gateway_storage(_cfg(target)) is None
        assert reads == [], "the legacy location must not be resolved for a refused target"
        assert not (target / "events.json").exists()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def test_a_config_dir_inside_a_git_checkout_is_refused(
    not_in_a_checkout, monkeypatch
) -> None:
    """Worktree dev daemons (``.dev/worktrees/<slug>`` — ``.git`` is a file there)
    and a land task that points pytest's basetemp inside the repo both live under
    a checkout; neither is an install."""
    repo = not_in_a_checkout / "repo"
    repo.mkdir()
    (repo / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
    target = _target(repo)

    reads: list[int] = []
    monkeypatch.setattr(
        gw_server, "_legacy_gateway_storage", lambda: reads.append(1) or not_in_a_checkout / "x"
    )
    assert gw_server._migration_target_is_real(target) is False
    assert gw_server._migrate_legacy_gateway_storage(_cfg(target)) is None
    assert reads == [], "the legacy location must not be resolved for a refused target"


def test_a_config_dir_without_a_config_yaml_is_refused(real_install, tmp_path) -> None:
    """A directory that never held an install's config is scratch, not a target."""
    target = _target(tmp_path, config_yaml=False)
    assert gw_server._migrate_legacy_gateway_storage(_cfg(target)) is None
    assert not (target / "events.json").exists()


def test_an_explicit_storage_dir_is_never_migrated(
    real_install, tmp_path, monkeypatch
) -> None:
    """``gateway.storage_dir`` is the operator's own choice; the migration exists to
    follow a DEFAULT that moved, never to second-guess a setting."""
    legacy = _legacy_tree(tmp_path)
    target = _target(tmp_path)
    reads: list[int] = []
    monkeypatch.setattr(
        gw_server, "_legacy_gateway_storage", lambda: reads.append(1) or legacy
    )
    assert gw_server._migrate_legacy_gateway_storage(_cfg(target, defaulted=False)) is None
    assert reads == []
    assert not (target / "events.json").exists()


def test_storage_dir_defaulted_tracks_whether_the_default_was_taken() -> None:
    assert gw_server.GatewayConfig({"gateway": {}}).storage_dir_defaulted is True
    assert (
        gw_server.GatewayConfig({"gateway": {"storage_dir": "/somewhere/else"}})
        .storage_dir_defaulted
        is False
    )


# ── the migration itself ───────────────────────────────────────────────────────


def test_legacy_state_is_copied_once_and_recorded(real_install, tmp_path, monkeypatch):
    legacy = _legacy_tree(tmp_path)
    target = _target(tmp_path)
    monkeypatch.setattr(gw_server, "_legacy_gateway_storage", lambda: legacy)
    recorded: dict = {}
    monkeypatch.setattr(
        "navig.core.incidents.record",
        lambda event, **data: recorded.update(event=event, data=data),
    )

    summary = gw_server._migrate_legacy_gateway_storage(_cfg(target))

    assert summary is not None, summary
    assert sorted(summary["copied"]) == sorted([*LEGACY_FILES, "sessions/"])
    for name in LEGACY_FILES:
        assert (target / name).read_text(encoding="utf-8") == (
            legacy / name
        ).read_text(encoding="utf-8")
    assert (target / "sessions" / "chat_greet.json").is_file()
    assert (target / gw_server._LEGACY_MIGRATION_MARKER).is_file()

    # Copy, never move or delete — the legacy tree is intact.
    assert (legacy / "events.json").is_file()
    assert (legacy / "sessions" / "chat_greet.json").is_file()

    # Out of scope: private memory and the workspace stay where they are.
    for name in OUT_OF_SCOPE:
        assert not (target / name).exists(), name

    assert recorded["event"] == "gateway_storage_migrated"
    assert recorded["data"]["path"] == str(target)
    assert recorded["data"]["legacy"] == str(legacy)

    # Idempotent: a second construction never runs it again.
    assert gw_server._migrate_legacy_gateway_storage(_cfg(target)) is None


def test_a_target_that_already_holds_state_is_never_merged(
    real_install, tmp_path, monkeypatch
) -> None:
    """Two histories in one storage dir would interleave event ids and session
    files; the rule is all-or-nothing."""
    legacy = _legacy_tree(tmp_path)
    target = _target(tmp_path)
    (target / "events.json").write_text('{"counter": 7, "pending": []}', encoding="utf-8")
    monkeypatch.setattr(gw_server, "_legacy_gateway_storage", lambda: legacy)

    assert gw_server._migrate_legacy_gateway_storage(_cfg(target)) is None
    assert (target / "events.json").read_text(encoding="utf-8") == (
        '{"counter": 7, "pending": []}'
    )
    assert not (target / "sessions").exists()
    assert (legacy / "events.json").is_file()


def test_an_empty_legacy_location_is_not_a_reason_to_migrate(
    real_install, tmp_path, monkeypatch
) -> None:
    """Nothing in the legacy location ⇒ nothing to do (and no marker written)."""
    legacy = tmp_path / "legacy-home" / ".navig"
    legacy.mkdir(parents=True)
    target = _target(tmp_path)
    monkeypatch.setattr(gw_server, "_legacy_gateway_storage", lambda: legacy)

    assert gw_server._migrate_legacy_gateway_storage(_cfg(target)) is None
    assert not (target / gw_server._LEGACY_MIGRATION_MARKER).exists()


def test_the_event_queue_sees_the_migrated_events_after_construction(
    real_install, tmp_path, monkeypatch
) -> None:
    """The acceptance criterion: the state is VISIBLE after construction.

    ``SystemEventQueue`` loads ``events.json`` in its constructor and its first
    save would replace anything arriving later with its own empty set — which is
    why the migration runs before the queue exists (pinned by the order test
    below) rather than somewhere convenient.
    """
    legacy = _legacy_tree(tmp_path)
    target = _target(tmp_path)
    monkeypatch.setattr(gw_server, "_legacy_gateway_storage", lambda: legacy)
    assert gw_server._migrate_legacy_gateway_storage(_cfg(target)) is not None

    from navig.gateway import system_events as se

    # The queue registers itself as a process-global; record and restore it so a
    # scratch-dir queue is not left where the next test in this process finds it.
    monkeypatch.setattr(se, "_GLOBAL_QUEUE", se._GLOBAL_QUEUE)
    queue = se.SystemEventQueue(target)
    assert [e.id for e in queue._pending.values()] == ["evt_migrated_1"]
    assert queue._event_counter == 7


def test_the_migration_runs_before_the_event_queue_is_built() -> None:
    """Ordering is load-bearing, so it is asserted rather than remembered."""
    import inspect

    src = inspect.getsource(gw_server.NavigGateway.__init__)
    assert src.index("_migrate_legacy_gateway_storage") < src.index("SystemEventQueue("), (
        "the migration must precede SystemEventQueue, which loads events.json in its "
        "constructor and would overwrite a later copy with an empty queue"
    )
