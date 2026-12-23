"""/trace reads daemon.log even when debug.log exists.

The log loop stopped at the first candidate that existed. debug.log is nearly
always there, and the daemon service writes its warnings to daemon.log — so
/trace said "no warnings" about a daemon that was failing.
"""

from __future__ import annotations

import pytest

from navig.gateway.channels.telegram_commands import TelegramCommandsMixin


class _FakeChannel(TelegramCommandsMixin):
    def __init__(self):
        self.sent: list[str] = []
        self._user_model_prefs: dict = {}

    async def send_message(self, chat_id, text, keyboard=None, **kwargs):
        self.sent.append(text)

    def _is_debug_mode(self, user_id):
        return False

    async def _probe_bridge_grid(self):
        return (False, "ws://127.0.0.1:42070")

    def _load_recent_messages(self, user_id, chat_id=0):
        return []


@pytest.mark.asyncio
async def test_daemon_log_warnings_show_behind_a_clean_debug_log(tmp_path, monkeypatch):
    (tmp_path / "debug.log").write_text("INFO all quiet\n", encoding="utf-8")
    (tmp_path / "daemon.log").write_text("ERROR supervisor gave up\n", encoding="utf-8")
    monkeypatch.setattr("navig.platform.paths.debug_log_path", lambda: tmp_path / "debug.log")
    monkeypatch.setattr("navig.platform.paths.log_dir", lambda: tmp_path)
    monkeypatch.setattr("navig.agent.turn_latency.read_last", lambda n=20: [])

    def _no_vault():
        raise RuntimeError("no vault in this test")

    monkeypatch.setattr("navig.vault.get_vault", _no_vault)

    chan = _FakeChannel()
    await chan._handle_trace(chat_id=1, user_id=1)

    assert chan.sent
    assert "Daemon log" in chan.sent[0], chan.sent[0]
    assert "supervisor gave up" in chan.sent[0]
