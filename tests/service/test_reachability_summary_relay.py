"""The reachability label says what the gateway will actually do.

Measured on a clean Ubuntu 24.04 VM (free tier): the final setup screen and
`navig service status` said "Reachability: tunnel" right after the operator chose
"Local-only — decide later", while nothing but SSH listened beyond loopback. A tunnel is
opened only by NavigGateway.start() — the daemon's `gateway` child, off by default — and
only when the relay gate allows it, so the label asks both.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from navig.commands import service as svc

pytestmark = pytest.mark.unit


def _setup(
    monkeypatch: pytest.MonkeyPatch, cloud: dict, *, relay_allowed: bool, gateway_child: bool = True,
) -> list[bool]:
    asked: list[bool] = []
    monkeypatch.setattr(
        "navig.daemon.entry._load_config", lambda: {"gateway": gateway_child},
    )
    monkeypatch.setattr(
        "navig.gateway_client.gateway_live_defaults", lambda: (8789, "127.0.0.1"),
    )
    monkeypatch.setattr(
        "navig.config.get_config_manager",
        lambda: SimpleNamespace(global_config={"cloud": cloud, "deck": {}}),
    )
    monkeypatch.setattr("navig.license.current_status", lambda: object())

    def _gate(_status):
        asked.append(True)
        return SimpleNamespace(allowed=relay_allowed)

    monkeypatch.setattr("navig.license.relay_gate.evaluate_relay_access", _gate)
    return asked


def test_free_install_without_a_relay_is_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, {}, relay_allowed=False)
    s = svc.reachability_summary()
    assert s["mode"] == "local-only"
    assert s["reach_url"] == "http://127.0.0.1:8789"


def test_a_relay_subscription_is_a_tunnel(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(monkeypatch, {}, relay_allowed=True)
    assert svc.reachability_summary()["mode"] == "tunnel"


def test_disabled_cloud_is_local_only_without_asking_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _setup(monkeypatch, {"enabled": False}, relay_allowed=True)
    assert svc.reachability_summary()["mode"] == "local-only"
    assert asked == []


@pytest.mark.parametrize(
    "cloud,mode",
    [
        ({"public_url": "https://brain.example.com"}, "direct"),
        ({"lighthouse_url": "https://edge.example.workers.dev"}, "lighthouse"),
    ],
)
def test_an_own_edge_never_depends_on_the_relay(
    monkeypatch: pytest.MonkeyPatch, cloud: dict, mode: str,
) -> None:
    asked = _setup(monkeypatch, cloud, relay_allowed=False)
    assert svc.reachability_summary()["mode"] == mode
    assert asked == []


def test_the_default_daemon_opens_no_tunnel(monkeypatch: pytest.MonkeyPatch) -> None:
    """The case the VM hit: free tier (relay ALLOWED, `solo_free`), default daemon config
    — the telegram-bot worker serves the deck but never starts the cloud manager."""
    asked = _setup(monkeypatch, {}, relay_allowed=True, gateway_child=False)
    assert svc.reachability_summary()["mode"] == "local-only"
    assert asked == []


# ── the Deck UI is claimed only where it exists ──────────────────────────────
# Measured on a fresh PyPI install: no Deck UI bundle (navig-deck is not published), the
# gateway served its status page, yet setup said "(the Deck API + UI)".


def test_no_bundle_means_api_only_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc, "deck_ui_installed", lambda: False)
    assert svc.gateway_label() == "the Deck API; no Deck UI installed"


def test_a_bundle_means_api_and_ui(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc, "deck_ui_installed", lambda: True)
    assert svc.gateway_label() == "the Deck API + UI"


def test_a_configured_static_dir_counts_as_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    monkeypatch.setattr("importlib.util.find_spec", lambda _name: None)
    monkeypatch.setattr(
        "navig.config.get_config_manager",
        lambda: SimpleNamespace(global_config={"deck": {"static_dir": str(tmp_path)}}),
    )
    assert svc.deck_ui_installed() is True


def test_deck_open_warns_before_opening_a_page_without_the_ui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from navig.commands import deck as deck_cmd

    monkeypatch.setattr(deck_cmd, "_resolve_deck_url", lambda: "http://127.0.0.1:8789")
    monkeypatch.setattr(svc, "deck_ui_installed", lambda: False)
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url))
    result = CliRunner().invoke(deck_cmd.deck_app, ["open"])
    assert result.exit_code == 0, result.output
    assert "Deck UI is not installed" in result.output
    assert opened == ["http://127.0.0.1:8789"]
