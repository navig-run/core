"""Shared isolation for the setup-journey tests (journey, plan, routes, CLI).

Every store the journey touches is pointed at a temp dir or a fake, by its OWN
resolution path — "config is isolated" does not imply "state is isolated":

* the journey record   → ``NAVIG_CONFIG_DIR`` (``journey.record_path`` reads it live)
* the planner          → a temp ``BoardStore`` via ``service._store`` (the planner tests' pattern)
* notify settings      → an in-memory dict behind ``prefs.get_settings`` / ``set_setting``
* the plugin host      → a fake with a fixed plugin set
* probes that would reach the real install (providers, devices, hosts, role) → fakes
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest


@dataclass
class FakePlugin:
    id: str
    enabled: bool = True
    error: str = ""
    health: Any = None


@dataclass
class FakeHost:
    plugins: dict[str, FakePlugin] = field(default_factory=dict)
    enable_calls: list[str] = field(default_factory=list)

    def get(self, plugin_id: str) -> FakePlugin | None:
        return self.plugins.get(plugin_id)

    def enable(self, plugin_id: str) -> FakePlugin:
        self.enable_calls.append(plugin_id)
        self.plugins[plugin_id].enabled = True
        return self.plugins[plugin_id]


class _Runtime:
    """The planner's reminder runtime, in memory (see tests/pim/test_planner_service.py)."""

    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}

    def create_reminder(self, user_id, chat_id, message, remind_at, *, bcid=None):  # noqa: ANN001
        rid = len(self.rows) + 1
        self.rows[rid] = {"id": rid, "message": message}
        return rid

    def cancel_reminder(self, reminder_id, user_id):  # noqa: ANN001
        return self.rows.pop(reminder_id, None) is not None

    def get_reminder(self, reminder_id):  # noqa: ANN001
        return self.rows.get(int(reminder_id))

    def list_upcoming(self, limit=50):  # noqa: ANN001
        return list(self.rows.values())[:limit]


@dataclass
class SetupEnv:
    config_dir: Path
    host: FakeHost
    notify: dict[str, Any]
    hosts: list[str]
    store: Any


@pytest.fixture
def setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SetupEnv:
    from navig.notify import prefs
    from navig.pim import reminders as pim_reminders
    from navig.pim import service
    from navig.store.board import BoardStore

    cfg = tmp_path / "config"
    cfg.mkdir()
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(cfg))

    store = BoardStore(tmp_path / "board.db")
    runtime = _Runtime()
    monkeypatch.setattr(service, "_store", lambda: store)
    monkeypatch.setattr(service, "_runtime", lambda: runtime)
    monkeypatch.setattr(service, "_SINK", None, raising=False)
    monkeypatch.setattr(pim_reminders, "_runtime_store", lambda: runtime)
    monkeypatch.setattr(pim_reminders, "_extension_is_off", lambda: False)
    monkeypatch.setattr(pim_reminders, "operator_delivery", lambda: (7, 7))

    notify: dict[str, Any] = {"quiet_hours_enabled": False, "quiet_hours_start": 23, "quiet_hours_end": 7}
    monkeypatch.setattr(prefs, "get_settings", lambda: dict(notify))
    monkeypatch.setattr(prefs, "set_setting", lambda k, v: notify.__setitem__(k, v))

    host = FakeHost({"navig-contacts": FakePlugin("navig-contacts", enabled=False),
                     "navig-github": FakePlugin("navig-github")})
    monkeypatch.setattr("navig.plugins.host.get_plugin_host", lambda: host)

    hosts: list[str] = []

    class _CM:
        def list_hosts(self) -> list[str]:
            return list(hosts)

    monkeypatch.setattr("navig.config.ConfigManager", _CM)
    # Probes that would read the real install.
    monkeypatch.setattr("navig.providers.connect.resolve_default", lambda _ws=None: None)
    devices: list[dict[str, Any]] = []
    monkeypatch.setattr("navig.store.os_devices.get_os_device_store",
                        lambda: type("S", (), {"list_devices": lambda self, **k: list(devices)})())
    return SetupEnv(config_dir=cfg, host=host, notify=notify, hosts=hosts, store=store)
