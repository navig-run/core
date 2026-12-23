"""A deck.api_key the config write could not save must be reported honestly.

When ``Config.save`` failed (read-only container), the boot log claimed the key "is
mirrored in the vault and will be restored on the next start" — before ``backup()`` had
even run, and ``backup()`` returns False with no vault or a locked one. With neither store
holding the key the next start mints a new one and re-identifies the install, so that case
must never claim a mirror and must record an incident ``navig doctor`` shows.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.integration

pytest.importorskip("aiohttp")

from aiohttp import web

KEY = "navig_generated_key_that_is_long_enough_123"


@pytest.fixture()
def isolated_config(tmp_path, monkeypatch):
    from navig.config import reset_config_manager
    from navig.core.shared_config import ConfigSingleton

    monkeypatch.setenv("NAVIG_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("NAVIG_DATA_DIR", str(tmp_path / "data"))
    reset_config_manager()
    ConfigSingleton._instance = None
    yield tmp_path
    reset_config_manager()
    ConfigSingleton._instance = None


class _ReadOnlyConfig:
    def get(self, key, default=None):
        return default

    def set(self, key, value, scope="global"):
        pass

    def save(self, scope="global"):
        raise PermissionError("read-only file system")


def _boot(monkeypatch, *, mirrored: bool) -> list[tuple[str, dict]]:
    import navig.core
    from navig.cloud import deck_key
    from navig.core import incidents
    from navig.gateway.deck import register_deck_routes

    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(incidents, "record", lambda ev, **d: seen.append((ev, d)))
    monkeypatch.setattr(deck_key, "resolve", lambda _k, min_len=16: (KEY, "generated"))
    monkeypatch.setattr(deck_key, "backup", lambda _k: mirrored)
    monkeypatch.setattr(deck_key, "note_generated", lambda *_a, **_k: None)
    monkeypatch.setattr(navig.core, "Config", _ReadOnlyConfig)
    register_deck_routes(web.Application(), bot_token="")
    return seen


def test_no_store_holds_the_key_never_claims_a_mirror(isolated_config, monkeypatch, log_messages):
    from navig.core import incidents

    seen = _boot(monkeypatch, mirrored=False)

    text = "\n".join(log_messages)
    assert "will be restored on the next start" not in text
    assert "NOR mirrored" in text
    assert KEY not in text, "the key itself must never reach the log"
    assert [ev for ev, _ in seen if ev == incidents.DECK_KEY_UNPERSISTED] == [
        incidents.DECK_KEY_UNPERSISTED
    ]
    assert incidents.DECK_KEY_UNPERSISTED in incidents.DESCRIPTIONS


def test_a_working_mirror_is_reported_as_such(isolated_config, monkeypatch, log_messages):
    from navig.core import incidents

    seen = _boot(monkeypatch, mirrored=True)

    assert any("will be restored on the next start" in m for m in log_messages)
    assert not [ev for ev, _ in seen if ev == incidents.DECK_KEY_UNPERSISTED]
