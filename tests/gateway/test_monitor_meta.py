"""The deck Monitors card shows a truthful requirement per monitor — webcam needs
Windows, connectivity needs Lighthouse, resources needs psutil."""

from __future__ import annotations

import pytest

from navig.gateway.deck.routes.notify import _monitor_availability


def test_webcam_requires_windows():
    assert _monitor_availability("webcam", mode="lighthouse", is_win=True, has_psutil=True) == (True, None)
    avail, req = _monitor_availability("webcam", mode="lighthouse", is_win=False, has_psutil=True)
    assert avail is False and req == "Windows only"


def test_connectivity_requires_lighthouse():
    assert _monitor_availability("connectivity", mode="lighthouse", is_win=True, has_psutil=True) == (True, None)
    avail, req = _monitor_availability("connectivity", mode="", is_win=True, has_psutil=True)
    assert avail is False and "Lighthouse" in req


def test_resources_requires_psutil():
    avail, req = _monitor_availability("resources", mode="", is_win=True, has_psutil=False)
    assert avail is False and req == "Needs psutil"
    assert _monitor_availability("resources", mode="", is_win=True, has_psutil=True) == (True, None)


def test_self_errors_always_available():
    assert _monitor_availability("self_errors", mode="", is_win=False, has_psutil=False) == (True, None)


# ── default-on: config_incidents is the one monitor that starts without a toggle ──
#
# The config-health push (a wiped config / re-identified deck key → a notification) was
# built across #279/#282/#289 but sat DORMANT — opt-in, off by default, so nobody got the
# alert unless they knew to flip it. It is now the single default-ON monitor: a missed
# rescue is exactly the silent bot-killer this surface exists to catch, and it is noiseless
# on a healthy install.


def test_config_incidents_defaults_on_at_both_the_gateway_and_the_deck():
    from navig.gateway.deck.routes.notify import _DEFAULT_ON
    from navig.gateway.server import NavigGateway

    assert "config_incidents" in NavigGateway.MONITORS_DEFAULT_ON
    assert "config_incidents" in _DEFAULT_ON


def test_monitor_defaults_agree():
    """The gateway (what starts at boot) and the deck card (what the operator sees) must
    never disagree about a monitor's default — a card showing OFF while the gateway runs it
    is exactly the kind of lie this session has been hunting."""
    from navig.gateway.deck.routes.notify import _DEFAULT_ON, _MONITOR_KEYS
    from navig.gateway.server import NavigGateway

    assert set(NavigGateway.MONITORS_DEFAULT_ON) == set(_DEFAULT_ON)
    # Every default-on monitor must actually be a known monitor on both sides.
    assert set(_DEFAULT_ON) <= set(NavigGateway.MONITOR_KEYS)
    assert set(_DEFAULT_ON) <= _MONITOR_KEYS


def test_deck_shows_default_on_when_unset_and_respects_an_explicit_disable():
    from navig.gateway.deck.routes.notify import _monitor_enabled

    class _Cfg:
        def __init__(self, **v):
            self._v = v

        def get(self, key, default=None):
            return self._v.get(key, default)

    # never toggled → shown ON (the default)
    assert _monitor_enabled(_Cfg(), "config_incidents") is True
    # an opt-in monitor never toggled → OFF
    assert _monitor_enabled(_Cfg(), "webcam") is False
    # explicit disable WINS over the default (a real bool from the deck toggle)
    assert _monitor_enabled(_Cfg(**{"monitors.config_incidents.enabled": False}), "config_incidents") is False
    # explicit enable of an opt-in monitor
    assert _monitor_enabled(_Cfg(**{"monitors.webcam.enabled": True}), "webcam") is True


def test_gateway_boot_starts_config_incidents_by_default(monkeypatch):
    """The boot path must start config_incidents when it was never configured, and NOT
    start it when explicitly disabled."""
    from navig.gateway.server import NavigGateway

    started: list[str] = []

    class _Fake:
        MONITOR_KEYS = NavigGateway.MONITOR_KEYS
        MONITORS_DEFAULT_ON = NavigGateway.MONITORS_DEFAULT_ON

        def __init__(self, monitors_cfg):
            self.config_manager = type("CM", (), {"global_config": {"monitors": monitors_cfg}})()
            self._monitor_tasks = {}

        def _start_monitor(self, name):
            started.append(name)

    # unset → config_incidents starts; opt-in monitors don't
    NavigGateway._init_notify_monitors(_Fake({}))
    assert "config_incidents" in started
    assert "webcam" not in started and "resources" not in started

    # explicitly disabled → does NOT start
    started.clear()
    NavigGateway._init_notify_monitors(_Fake({"config_incidents": {"enabled": False}}))
    assert "config_incidents" not in started


# ── the raw-string config gotcha: `navig config set ... false` must actually disable ──
#
# `navig config set monitors.x.enabled false` persists the STRING "false", which is truthy
# in Python. The gateway boot used a raw truthiness check → it started a monitor the
# operator had just disabled, while the deck card (coercing via _truthy) showed it OFF. The
# two must coerce identically or the card lies about what the daemon is doing.


def test_monitor_enabled_coercion_matches_the_deck():
    from navig.gateway.deck.routes.notify import _truthy as deck_truthy
    from navig.gateway.server import _monitor_enabled_truthy as gw_truthy

    for v in (True, False, "true", "false", "1", "0", "yes", "no", "True", "False", "", "foo", None):
        assert gw_truthy(v) == deck_truthy(v), f"gateway and deck disagree on {v!r}"


def test_boot_honors_a_string_false_from_navig_config_set(monkeypatch):
    """The regression: `navig config set monitors.config_incidents.enabled false` stores
    the STRING 'false'; boot must NOT start the monitor (it used to, via raw truthiness)."""
    from navig.gateway.server import NavigGateway

    started: list[str] = []

    class _Fake:
        MONITOR_KEYS = NavigGateway.MONITOR_KEYS
        MONITORS_DEFAULT_ON = NavigGateway.MONITORS_DEFAULT_ON

        def __init__(self, monitors_cfg):
            self.config_manager = type("CM", (), {"global_config": {"monitors": monitors_cfg}})()
            self._monitor_tasks = {}

        def _start_monitor(self, name):
            started.append(name)

    # string "false" disables the default-on monitor
    NavigGateway._init_notify_monitors(_Fake({"config_incidents": {"enabled": "false"}}))
    assert "config_incidents" not in started, '"false" (string) must disable the monitor'

    # string "true" enables an otherwise-opt-in monitor
    started.clear()
    NavigGateway._init_notify_monitors(_Fake({"webcam": {"enabled": "true"}}))
    assert "webcam" in started, '"true" (string) must enable the monitor'

    # real bool False (the deck toggle) also disables
    started.clear()
    NavigGateway._init_notify_monitors(_Fake({"config_incidents": {"enabled": False}}))
    assert "config_incidents" not in started


def test_monitor_toggle_honors_on_off_and_case():
    """Migrating to the canonical coercion fixes the old case-sensitive whitelist:
    `config set monitors.x.enabled on/ON/Off/…` (raw strings) now resolve correctly.
    The old `_truthy` only matched (True,"1","true","yes","True"), so "ON"/"on"/"off"
    all silently read as OFF (a monitor the operator toggled would ignore them)."""
    from navig.gateway.deck.routes.notify import _monitor_enabled, _truthy
    from navig.gateway.server import _monitor_enabled_truthy as gw_truthy

    class _Cfg:
        def __init__(self, **v):
            self._v = v

        def get(self, key, default=None):
            return self._v.get(key, default)

    # on/ON/yes/… enable an opt-in monitor (previously read as OFF)
    for on in ("on", "ON", "On", "yes", "1", "true", "TRUE"):
        assert _monitor_enabled(_Cfg(**{"monitors.webcam.enabled": on}), "webcam") is True, on
    # off/OFF/no/… disable a default-on monitor (previously read as ON)
    for off in ("off", "OFF", "no", "0", "false", "False", ""):
        assert _monitor_enabled(
            _Cfg(**{"monitors.config_incidents.enabled": off}), "config_incidents"
        ) is False, off
    # deck and gateway must still coerce identically across the newly-handled tokens
    for v in ("on", "ON", "off", "OFF", "TRUE", "no", "yes"):
        assert _truthy(v) == gw_truthy(v), v


def test_section_enabled_coerces_config_set_string_toggles():
    """The gateway boots channels (telegram/sms/discord/cloud/mesh/deck/…) from
    `<section>_cfg.get("enabled", <default>)`. `navig config set <section>.enabled false`
    stores the STRING "false" (truthy) — a raw read would leave the channel ON. The
    `_section_enabled` helper routes those through the canonical coercion."""
    from navig.gateway.server import _section_enabled

    # the footgun: a config-set string "false"/"0"/"off" DISABLES a default-on channel
    for off in ("false", "False", "0", "off", "OFF", "no", ""):
        assert _section_enabled({"enabled": off}, True) is False, off
    # a config-set string "true"/"1"/"on" ENABLES a default-off channel
    for on in ("true", "True", "1", "on", "ON", "yes"):
        assert _section_enabled({"enabled": on}, False) is True, on
    # real bools pass through unchanged (onboarding sets these programmatically)
    assert _section_enabled({"enabled": True}, False) is True
    assert _section_enabled({"enabled": False}, True) is False
    # a missing key, an empty section, or a non-mapping → the caller's default
    assert _section_enabled({}, True) is True
    assert _section_enabled({}, False) is False
    assert _section_enabled(None, True) is True
    assert _section_enabled("nonsense", False) is False


# ── the THIRD reader of monitors.*.enabled ────────────────────────────────────
#
# The deck (`deck/routes/notify._truthy`) and the gateway
# (`server._monitor_enabled_truthy`) both use coerce_bool and are pinned to each other
# above. `cloud/manager._connectivity_enabled` was a third reader agreeing with
# neither: it used a hand-rolled `in (True, "1", "true", "yes", "True")` that missed
# "on"/"ON"/"TRUE"/"y" and the int 1 — so the documented
# `navig config set monitors.connectivity.enabled on` left the monitor OFF. It also
# read through `Config()`, which serves the snapshot loaded at process start, so a
# toggle needed a daemon restart.
#
# This is the gate ConnectivityReporter consults before every send, so getting it
# wrong silences the "brain offline" alert entirely.


@pytest.fixture
def connectivity_config(tmp_path, monkeypatch):
    """Write a real monitors.connectivity.enabled into an isolated config dir."""
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path))

    from navig import config as config_mod
    from navig.core import shared_config

    def _write(literal: str | None) -> None:
        config_mod.reset_config_manager()
        monkeypatch.setattr(shared_config.ConfigSingleton, "_instance", None, raising=False)
        body = "{}\n" if literal is None else (
            f"monitors:\n  connectivity:\n    enabled: {literal}\n"
        )
        (tmp_path / "config.yaml").write_text(body, encoding="utf-8")

    yield _write
    config_mod.reset_config_manager()
    monkeypatch.setattr(shared_config.ConfigSingleton, "_instance", None, raising=False)


@pytest.mark.parametrize("literal", ["'on'", "'ON'", "'true'", "'yes'", "'1'", "true"])
def test_connectivity_gate_enables_on_every_documented_form(connectivity_config, literal):
    from navig.cloud.manager import _connectivity_enabled

    connectivity_config(literal)
    assert _connectivity_enabled() is True, f"{literal} failed to enable the monitor"


@pytest.mark.parametrize("literal", ["'off'", "'false'", "'no'", "'0'", "false"])
def test_connectivity_gate_disables_on_every_documented_form(connectivity_config, literal):
    from navig.cloud.manager import _connectivity_enabled

    connectivity_config(literal)
    assert _connectivity_enabled() is False, f"{literal} failed to disable the monitor"


def test_connectivity_gate_defaults_off_when_unset(connectivity_config):
    """Connectivity is opt-in — only config_incidents is in MONITORS_DEFAULT_ON."""
    from navig.cloud.manager import _connectivity_enabled

    connectivity_config(None)
    assert _connectivity_enabled() is False


def test_connectivity_gate_agrees_with_the_deck_and_gateway(connectivity_config):
    """All THREE readers must resolve the same config value identically."""
    from navig.cloud.manager import _connectivity_enabled
    from navig.gateway.deck.routes.notify import _truthy as deck_truthy
    from navig.gateway.server import _monitor_enabled_truthy as gw_truthy

    for literal, raw in (("'on'", "on"), ("'false'", "false"), ("'YES'", "YES"), ("'0'", "0")):
        connectivity_config(literal)
        gate = _connectivity_enabled()
        assert gate == deck_truthy(raw) == gw_truthy(raw), (
            f"the cloud gate disagrees with the deck/gateway on {raw!r}: "
            f"gate={gate} deck={deck_truthy(raw)} gateway={gw_truthy(raw)}"
        )


def test_connectivity_gate_picks_up_a_toggle_without_a_restart(connectivity_config):
    from navig.cloud.manager import _connectivity_enabled

    connectivity_config("'off'")
    assert _connectivity_enabled() is False

    # `navig config set …` from another process, mid-run. No cache reset — the point.
    import os

    from navig.platform.paths import config_dir

    path = config_dir() / "config.yaml"
    before = path.stat().st_mtime_ns
    path.write_text("monitors:\n  connectivity:\n    enabled: 'on'\n", encoding="utf-8")
    # Same clock tick as the first write: the mtime alone cannot tell them apart.
    os.utime(path, ns=(before, before))
    assert _connectivity_enabled() is True, "the gate is serving a boot-time snapshot"
