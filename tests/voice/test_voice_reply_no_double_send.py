"""A successful MiMo voice upload must end the reply — not fall through to Edge.

`_send_voice_file()` returned None on success while the MiMo and OpenRouter branches
did `sent = await self._send_voice_file(...)`, `if sent: return True`. Every
successful upload therefore read as a failure and the next provider ran too: a
duplicate voice reply, and possibly a second provider billed.
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path

from navig.gateway.channels.telegram_voice import TelegramVoiceMixin


class _Result:
    def __init__(self, path: Path) -> None:
        self.success = True
        self.audio_path = path


def _fake_tts_module(audio: Path, synthesized: list[str]) -> types.ModuleType:
    mod = types.ModuleType("navig.voice.tts")

    class TTSProvider:
        MIMO = "mimo"
        OPENROUTER = "openrouter"

    class TTSConfig:
        def __init__(self, provider=None, fallback_providers=None):
            self.provider = provider

    class TTS:
        def __init__(self, config):
            self.config = config

        @staticmethod
        def _resolve_api_key(provider, env):
            return "key" if provider == "mimo" else None

        async def synthesize(self, text):
            synthesized.append(self.config.provider)
            return _Result(audio)

    mod.TTS, mod.TTSConfig, mod.TTSProvider = TTS, TTSConfig, TTSProvider
    return mod


class _Chan(TelegramVoiceMixin):
    def __init__(self) -> None:
        self.uploads: list[str] = []

    async def _api_call_multipart(self, method, data=None, files=None):
        self.uploads.append(method)
        return {"ok": True, "result": {"message_id": 1}}


def test_a_successful_mimo_upload_returns_without_trying_edge(monkeypatch, tmp_path):
    audio = tmp_path / "reply.mp3"
    audio.write_bytes(b"ID3fake")
    synthesized: list[str] = []
    monkeypatch.setitem(sys.modules, "navig.voice.tts", _fake_tts_module(audio, synthesized))

    edge = types.ModuleType("edge_tts")
    edge_used: list[str] = []

    class Communicate:
        def __init__(self, text, voice):
            edge_used.append(voice)

        async def save(self, path):
            Path(path).write_bytes(b"edge")

    edge.Communicate = Communicate
    monkeypatch.setitem(sys.modules, "edge_tts", edge)

    ch = _Chan()
    session = types.SimpleNamespace(tts_provider="auto", _stt_lang="en")
    ok = asyncio.run(ch._send_voice_reply(1, "hello there", session))

    assert ok is True
    assert synthesized == ["mimo"]
    assert ch.uploads == ["sendVoice"], f"expected one upload, got {ch.uploads}"
    assert edge_used == [], "a successful MiMo reply fell through to Edge TTS"
