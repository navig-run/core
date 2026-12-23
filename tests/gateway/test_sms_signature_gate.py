"""Regression: the ``sms.verify_signature`` security toggle must be reachable.

This toggle was silently STUCK OFF for a period: ``get_config_manager().get(...)``
raised ``AttributeError`` (ConfigManager had no ``.get``), the bare ``except`` swallowed
it, and enforcement defaulted off — so an operator who ran
``navig config set sms.verify_signature true`` got NO Twilio signature verification while
every light stayed green. ``.get`` was added, and the gate now goes through the canonical
``coerce_bool`` (the value is stored as the raw string ``"true"``). These lock the behavior:

  * unset            → no enforcement (opt-in default)
  * string "true"    → enforcement ON  → a request with no signature is REJECTED
  * string "false"   → enforcement OFF (the config-set footgun, handled)
"""

import pytest
from aiohttp.test_utils import make_mocked_request

from navig.gateway.routes.sms_webhook import _signature_ok


class _FakeCM:
    """Minimal stand-in for ConfigManager returning a fixed sms.verify_signature."""

    def __init__(self, value):
        self._value = value

    def get(self, key, default=None):
        return self._value if key == "sms.verify_signature" else default

    get_live = get


@pytest.fixture
def set_verify(monkeypatch):
    def _install(value):
        import navig.config as cfg

        monkeypatch.setattr(cfg, "get_config_manager", lambda: _FakeCM(value))

    return _install


def test_unset_means_no_enforcement(set_verify):
    """Opt-in default: with the toggle absent, intake is never blocked."""
    set_verify(None)
    req = make_mocked_request("POST", "/sms/webhook")
    assert _signature_ok(req, {}) is True


def test_string_true_enables_enforcement_and_rejects_unsigned(set_verify):
    """The security regression: `navig config set sms.verify_signature true` stores the
    STRING "true" — enforcement must switch ON and reject a request with no signature."""
    set_verify("true")
    req = make_mocked_request("POST", "/sms/webhook")  # no X-Twilio-Signature header
    assert _signature_ok(req, {}) is False


def test_string_false_disables_enforcement(set_verify):
    """The footgun: the string "false" must read as OFF, not truthy."""
    set_verify("false")
    req = make_mocked_request("POST", "/sms/webhook")
    assert _signature_ok(req, {}) is True


def test_real_bool_true_also_enforces(set_verify):
    set_verify(True)
    req = make_mocked_request("POST", "/sms/webhook")
    assert _signature_ok(req, {}) is False


def test_the_toggle_is_read_live_not_from_the_boot_snapshot(monkeypatch):
    """In the daemon `get()` serves the process-lifetime snapshot: an operator who ran
    `navig config set sms.verify_signature true` got no verification until a restart."""
    import navig.config as cfg

    class _StaleSnapshotCM:
        def get(self, key, default=None):
            return default  # the snapshot from before the operator's change

        def get_live(self, key, default=None):
            return "true" if key == "sms.verify_signature" else default

    monkeypatch.setattr(cfg, "get_config_manager", lambda: _StaleSnapshotCM())
    req = make_mocked_request("POST", "/sms/webhook")
    assert _signature_ok(req, {}) is False


def test_enabling_from_another_process_takes_effect_without_a_restart(tmp_path, monkeypatch):
    """The CLI writes config.yaml from a separate process; the running gateway's cached
    snapshot must not keep accepting unsigned texts after the toggle is switched on."""
    import os

    import navig.config as cfg

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(cfg_dir))
    cfg.reset_config_manager()
    try:
        cm = cfg.get_config_manager()
        path = cm.global_config_path
        path.write_text("sms:\n  verify_signature: false\n", encoding="utf-8")
        cm.refresh_global_config()
        req = make_mocked_request("POST", "/sms/webhook")
        assert _signature_ok(req, {}) is True  # off: the snapshot is now cached

        # `navig config set sms.verify_signature true` from a terminal.
        path.write_text("sms:\n  verify_signature: 'true'\n", encoding="utf-8")
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))

        assert _signature_ok(make_mocked_request("POST", "/sms/webhook"), {}) is False
    finally:
        cfg.reset_config_manager()


class _EdgeCM:
    def __init__(self, values):
        self._values = values

    def refresh_global_config(self):
        return {}

    def get(self, key, default=None):
        return self._values.get(key, default)


def test_lighthouse_sms_url_honours_the_environment_edge(monkeypatch):
    """An env-only Lighthouse setup (NAVIG_LIGHTHOUSE_URL, no config key) is supported by
    the uplink; the signed URL must use that edge, not fall back to loopback."""
    import navig.config as cfg
    from navig.cloud.uplink import api_key_hash
    from navig.gateway.routes.sms_webhook import _lighthouse_sms_url

    monkeypatch.setattr(cfg, "get_config_manager", lambda: _EdgeCM({"deck.api_key": "k"}))
    monkeypatch.setenv("NAVIG_LIGHTHOUSE_URL", "https://edge/")
    assert _lighthouse_sms_url() == f"https://edge/sms/{api_key_hash('k')}"


def test_lighthouse_sms_url_prefers_the_config_edge(monkeypatch):
    import navig.config as cfg
    from navig.cloud.uplink import api_key_hash
    from navig.gateway.routes.sms_webhook import _lighthouse_sms_url

    monkeypatch.setattr(
        cfg,
        "get_config_manager",
        lambda: _EdgeCM({"deck.api_key": "k", "cloud.lighthouse_url": "https://cfg"}),
    )
    monkeypatch.setenv("NAVIG_LIGHTHOUSE_URL", "https://env")
    assert _lighthouse_sms_url() == f"https://cfg/sms/{api_key_hash('k')}"
