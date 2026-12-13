"""A changed ``heartbeat`` section reaches the running heartbeat on config reload.

``ConfigWatcher`` calls ``NavigGateway._load_config()`` when the config file changes. That
rebuilt the gateway's own config but left the heartbeat runner on the values it was started
with, so a new interval only applied after a daemon restart. The handler meant to do this
(``_on_config_reload``) was never registered and called a method the runner does not have.
"""

from __future__ import annotations

from types import SimpleNamespace

from navig.gateway.server import NavigGateway
from navig.heartbeat import HeartbeatConfig


def _gateway(raw_config: dict, runner) -> SimpleNamespace:
    gateway = SimpleNamespace(
        config_manager=SimpleNamespace(global_config=raw_config),
        config=SimpleNamespace(auth_token=None),
        heartbeat_runner=runner,
    )
    gateway._reload_heartbeat_config = lambda raw: NavigGateway._reload_heartbeat_config(
        gateway, raw
    )
    return gateway


def test_a_new_interval_reaches_the_running_heartbeat() -> None:
    runner = SimpleNamespace(config=HeartbeatConfig.from_dict({"interval": 30}))
    gateway = _gateway({"heartbeat": {"interval": 5}}, runner)

    NavigGateway._load_config(gateway)

    assert runner.config.interval_minutes == 5


def test_an_unchanged_section_keeps_the_same_config_object() -> None:
    original = HeartbeatConfig.from_dict({"interval": 30})
    runner = SimpleNamespace(config=original)
    gateway = _gateway({"heartbeat": {"interval": 30}}, runner)

    NavigGateway._load_config(gateway)

    assert runner.config is original


def test_reload_without_a_running_heartbeat_does_nothing() -> None:
    gateway = _gateway({"heartbeat": {"interval": 5}}, None)

    NavigGateway._load_config(gateway)

    assert gateway.heartbeat_runner is None


def test_a_malformed_section_leaves_the_running_config_alone() -> None:
    original = HeartbeatConfig.from_dict({"interval": 30})
    runner = SimpleNamespace(config=original)
    gateway = _gateway({}, runner)

    NavigGateway._reload_heartbeat_config(gateway, {"heartbeat": "every 5m"})

    assert runner.config is original
