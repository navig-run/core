"""
Voice Input Handler for NAVIG Agent

Provides a unified transcription interface for the agent layer with
support for faster-whisper (local GPU/CPU), OpenAI Whisper API, and
Deepgram — routing through the existing navig.voice.stt module where
possible and adding faster-whisper as a high-performance local option.

Usage:
    from navig.agent.voice_input import VoiceInputHandler

    handler = VoiceInputHandler()
    result = await handler.transcribe("recording.mp3")
    print(result.text)

    # Telegram OGG/Opus shortcut
    result = await handler.transcribe_ogg_opus(ogg_bytes)
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from navig.plugins.require import requires_plugin

logger = logging.getLogger("navig.agent.voice_input")

# Supported audio extensions (all formats accepted by STT providers)
SUPPORTED_AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".wav", ".flac", ".ogg", ".oga", ".m4a", ".webm", ".opus", ".mp4"}
)

# Limits
MAX_AUDIO_SIZE_MB: int = 25
MAX_AUDIO_DURATION_SECONDS: int = 120  # 2 minutes


# ---------------------------------------------------------------------------
# Configuration types
# ---------------------------------------------------------------------------


class TranscriptionBackend(str, Enum):
    """Transcription backend selection."""

    MIMO = "mimo"
    FASTER_WHISPER = "faster_whisper"
    WHISPER_API = "whisper_api"
    WHISPER_LOCAL = "whisper_local"
    DEEPGRAM = "deepgram"
    NONE = "none"


def _whisper_source(audio_path: Path | str):  # noqa: ANN202 — ndarray or str
    """What to hand faster-whisper: ffmpeg-decoded samples when navig-audio can make
    them, else the path. faster-whisper's own PyAV decoder passes ``metadata_errors=``,
    which PyAV 14+ rejects, so on a current PyAV the path alone fails every file."""
    try:
        from navig.voice.stt import decode_pcm16k  # noqa: PLC0415 — navig-audio plugin

        samples = decode_pcm16k(audio_path)
    except Exception:  # noqa: BLE001 — plugin absent or decode failed: old behaviour
        samples = None
    return str(audio_path) if samples is None else samples


@dataclass
class TranscriptionConfig:
    """Configuration for VoiceInputHandler."""

    backend: TranscriptionBackend = TranscriptionBackend.NONE
    model: str = "base"  # faster-whisper model size: tiny, base, small, medium, large-v3
    language: str | None = None  # None = auto-detect
    api_key: str | None = None  # Override for Whisper API / Deepgram
    max_audio_seconds: int = MAX_AUDIO_DURATION_SECONDS
    max_file_size_mb: int = MAX_AUDIO_SIZE_MB
    device: str = "auto"  # faster-whisper: "auto", "cpu", "cuda"
    compute_type: str = "int8"  # faster-whisper: "int8", "float16", "float32"


@dataclass
class TranscriptionResult:
    """Result from voice transcription."""

    success: bool
    text: str | None = None
    language: str | None = None
    duration_ms: int | None = None
    backend: TranscriptionBackend | None = None
    confidence: float | None = None
    error: str | None = None
    segments: list[dict] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.success and bool(self.text)


# ---------------------------------------------------------------------------
# Backend detection
# ---------------------------------------------------------------------------


#: What to tell a user who has no way to transcribe speech. ONE string: the
#: transcriber's own error and every caller's "I couldn't listen" note read from
#: it, so the advice cannot drift between the two places a user meets it.
STT_INSTALL_HINT = (
    "install faster-whisper (pip install faster-whisper) "
    "or set OPENAI_API_KEY / DEEPGRAM_API_KEY"
)


def stt_unavailable_reason() -> str | None:
    """Why speech cannot be transcribed on this install, or None when it can.

    The mirror of :func:`navig.core.ocr.ocr_unavailable_reason`, and it exists for
    the same reason: without it, "this clip is silent" and "I have no way to
    listen" reach the user as the *same* answer — an empty result — and the second
    one is a missing dependency the user could fix in one command.

    Reads the handler's OWN resolved backend rather than re-detecting, so it can
    never disagree with what :meth:`VoiceInputHandler.transcribe` will do (a
    status light that calls a different function from the consumer is how a green
    light comes to sit over a broken install).
    """
    try:
        return (
            "no transcription backend is installed"
            if get_voice_handler().config.backend == TranscriptionBackend.NONE
            else None
        )
    except Exception:  # noqa: BLE001 — a caveat must never break the answer it annotates
        return None


def detect_transcription_backend() -> TranscriptionBackend:
    """Auto-detect the best available transcription backend.

    Priority:
      1. MiMo ASR        (API, keyed, $0.074/h — the operator's chosen primary)
      2. faster-whisper  (local, fast, no API key)
      3. Deepgram        (API, fast, needs key)
      4. Whisper API     (API, OpenAI, needs key)
      5. whisper local   (openai-whisper, slow, no API key)
      6. NONE            (nothing available)
    """
    # 1. MiMo ASR key?
    if _resolve_key("mimo/api-key", "MIMO_API_KEY"):
        return TranscriptionBackend.MIMO

    # 2. faster-whisper
    try:
        import faster_whisper  # noqa: F401

        return TranscriptionBackend.FASTER_WHISPER
    except ImportError:
        pass

    # 3. Deepgram key?
    if _resolve_key("deepgram/api-key", "DEEPGRAM_API_KEY", "DEEPGRAM_KEY"):
        return TranscriptionBackend.DEEPGRAM

    # 4. OpenAI Whisper API
    if _resolve_key("openai/api-key", "OPENAI_API_KEY"):
        return TranscriptionBackend.WHISPER_API

    # 5. openai-whisper local
    try:
        import whisper  # noqa: F401

        return TranscriptionBackend.WHISPER_LOCAL
    except ImportError:
        pass

    return TranscriptionBackend.NONE


def _resolve_key(*names: str) -> str | None:
    """Try the vault (by provider) then environment variables; return first hit.

    Keys added via ``navig vault set <provider> <key>`` live under the provider,
    resolved by the vault's canonical ``get_api_key`` — not a literal
    ``provider/api-key`` label. ``/`` names are treated as ``provider/data_key``;
    plain names are env vars.
    """
    try:
        from navig.vault import get_vault

        vault = get_vault()
        for name in names:
            if "/" in name:  # provider/data_key style label
                provider = name.split("/", 1)[0]
                try:
                    key = vault.get_api_key(provider)
                    if key:
                        return str(key)
                except Exception:  # noqa: BLE001
                    pass
                for label in (provider, f"{provider}/api_key", name):
                    try:
                        s = vault.get_secret(label)
                        if s:
                            return str(s)
                    except Exception:  # noqa: BLE001 — KeyError on missing label is expected
                        continue
    except Exception as exc:  # noqa: BLE001
        logger.debug("Voice key vault lookup failed: %s", exc)
    # Env vars
    for name in names:
        if "/" not in name:
            val = os.environ.get(name)
            if val:
                return val
    return None


# ---------------------------------------------------------------------------
# VoiceInputHandler
# ---------------------------------------------------------------------------


class VoiceInputHandler:
    """Unified voice-to-text handler for the NAVIG agent layer.

    Wraps the existing ``navig.voice.stt.STT`` engine for API-based providers
    and adds faster-whisper as a first-class local backend.
    """

    def __init__(self, config: TranscriptionConfig | None = None):
        if config is None:
            config = TranscriptionConfig()
        if config.backend == TranscriptionBackend.NONE:
            config.backend = detect_transcription_backend()
        self.config = config

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    async def transcribe(
        self,
        audio_path: str | Path,
        *,
        language: str | None = None,
    ) -> TranscriptionResult:
        """Transcribe an audio file to text.

        Args:
            audio_path: Path to any supported audio file.
            language:   Override language code (None = auto-detect).

        Returns:
            TranscriptionResult with text or error details.
        """
        path = Path(audio_path)

        # ── Validate ──────────────────────────────────────────────────
        if not path.exists():
            return TranscriptionResult(success=False, error=f"Audio file not found: {path}")

        if path.suffix.lower() not in SUPPORTED_AUDIO_EXTENSIONS:
            return TranscriptionResult(
                success=False,
                error=(
                    f"Unsupported format: {path.suffix}. "
                    f"Supported: {', '.join(sorted(SUPPORTED_AUDIO_EXTENSIONS))}"
                ),
            )

        size_mb = path.stat().st_size / (1024 * 1024)
        if size_mb > self.config.max_file_size_mb:
            return TranscriptionResult(
                success=False,
                error=f"File too large: {size_mb:.1f} MB (max {self.config.max_file_size_mb} MB)",
            )

        # ── Check backend ─────────────────────────────────────────────
        if self.config.backend == TranscriptionBackend.NONE:
            return TranscriptionResult(
                success=False,
                error=f"No transcription backend available. To enable it, {STT_INSTALL_HINT}.",
            )

        # `user.language` is written by a human, so it holds a NAME ("Russian").
        # Speech models take ISO codes and reject anything else outright, so the
        # name has to be converted HERE — at the one seam every backend passes
        # through — rather than at each caller, which is how a pinned language
        # came to switch transcription off across navig instead of steering it.
        # An unmappable value becomes None, i.e. auto-detect, never a hard fail.
        from navig.core.language import language_code

        lang = language_code(language or self.config.language)

        # ── Dispatch ──────────────────────────────────────────────────
        if self.config.backend == TranscriptionBackend.FASTER_WHISPER:
            return await self._transcribe_faster_whisper(path, lang)

        # API-based backends delegate to existing STT class
        return await self._transcribe_via_stt(path, lang)

    async def transcribe_ogg_opus(
        self,
        ogg_bytes: bytes,
        *,
        language: str | None = None,
    ) -> TranscriptionResult:
        """Transcribe Telegram OGG/Opus voice data from raw bytes.

        Writes bytes to a temp .ogg file and runs normal transcription.
        """
        if not ogg_bytes:
            return TranscriptionResult(success=False, error="Empty audio data")

        size_mb = len(ogg_bytes) / (1024 * 1024)
        if size_mb > self.config.max_file_size_mb:
            return TranscriptionResult(
                success=False,
                error=f"Audio too large: {size_mb:.1f} MB (max {self.config.max_file_size_mb} MB)",
            )

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
                tmp.write(ogg_bytes)
                tmp_path = Path(tmp.name)

            return await self.transcribe(tmp_path, language=language)
        finally:
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------ #
    # faster-whisper backend
    # ------------------------------------------------------------------ #

    async def _transcribe_faster_whisper(
        self,
        audio_path: Path,
        language: str | None,
    ) -> TranscriptionResult:
        """Local transcription via faster-whisper (CTranslate2)."""
        try:
            from faster_whisper import WhisperModel
        except ImportError:
            return TranscriptionResult(
                success=False,
                error="faster-whisper not installed. Install with: pip install faster-whisper",
            )

        model_size = self.config.model
        device = self.config.device
        compute_type = self.config.compute_type

        loop = asyncio.get_running_loop()

        def _run() -> TranscriptionResult:
            import time

            t0 = time.monotonic()
            try:
                model = WhisperModel(
                    model_size,
                    device=device,
                    compute_type=compute_type,
                )
                segments_iter, info = model.transcribe(
                    _whisper_source(audio_path),
                    language=language,
                    beam_size=5,
                    vad_filter=True,
                )

                text_parts: list[str] = []
                seg_list: list[dict] = []
                for seg in segments_iter:
                    text_parts.append(seg.text.strip())
                    seg_list.append(
                        {
                            "start": seg.start,
                            "end": seg.end,
                            "text": seg.text.strip(),
                        }
                    )

                full_text = " ".join(text_parts).strip()
                duration_ms = int((time.monotonic() - t0) * 1000)
                detected_lang = info.language if info.language else language

                return TranscriptionResult(
                    success=bool(full_text),
                    text=full_text or None,
                    language=detected_lang,
                    duration_ms=duration_ms,
                    backend=TranscriptionBackend.FASTER_WHISPER,
                    confidence=info.language_probability
                    if hasattr(info, "language_probability")
                    else None,
                    segments=seg_list,
                )
            except Exception as exc:
                return TranscriptionResult(
                    success=False,
                    error=f"faster-whisper error: {exc}",
                    backend=TranscriptionBackend.FASTER_WHISPER,
                )

        return await loop.run_in_executor(None, _run)

    # ------------------------------------------------------------------ #
    # Delegate to existing navig.voice.stt
    # ------------------------------------------------------------------ #

    async def _transcribe_via_stt(
        self,
        audio_path: Path,
        language: str | None,
    ) -> TranscriptionResult:
        """Route API-based backends through the existing STT class."""
        # The STT engines live in the navig-audio plugin (navig.voice.* is a thin
        # forwarding shim). The user explicitly asked to transcribe, so silently
        # skipping is wrong — name the plugin instead of surfacing a raw
        # "No module named 'navig_audio'" into the crash handler.
        with requires_plugin("navig-audio", "Speech-to-text"):
            from navig.voice.stt import STT, STTConfig, STTProvider

        provider_map = {
            TranscriptionBackend.MIMO: STTProvider.MIMO,
            TranscriptionBackend.DEEPGRAM: STTProvider.DEEPGRAM,
            TranscriptionBackend.WHISPER_API: STTProvider.WHISPER_API,
            TranscriptionBackend.WHISPER_LOCAL: STTProvider.WHISPER_LOCAL,
        }
        stt_provider = provider_map.get(self.config.backend)
        if stt_provider is None:
            return TranscriptionResult(
                success=False,
                error=f"Cannot map backend {self.config.backend} to STT provider",
            )

        stt_config = STTConfig(
            provider=stt_provider,
            language=language or "en",
            detect_language=language is None,
        )
        stt = STT(config=stt_config)
        result = await stt.transcribe(audio_path)

        return TranscriptionResult(
            success=result.success,
            text=result.text,
            language=result.language,
            duration_ms=result.duration_ms,
            backend=self.config.backend,
            confidence=result.confidence,
            error=result.error,
            segments=result.segments or [],
        )


# ---------------------------------------------------------------------------
# Module-level convenience
# ---------------------------------------------------------------------------

_default_handler: VoiceInputHandler | None = None


def get_voice_handler(config: TranscriptionConfig | None = None) -> VoiceInputHandler:
    """Return (or create) the default VoiceInputHandler singleton."""
    global _default_handler
    if _default_handler is None:
        _default_handler = VoiceInputHandler(config=config)
    return _default_handler


async def transcribe_audio(
    audio_path: str | Path,
    *,
    language: str | None = None,
) -> str | None:
    """Convenience: transcribe file and return text or None."""
    handler = get_voice_handler()
    result = await handler.transcribe(audio_path, language=language)
    return result.text if result.success else None
