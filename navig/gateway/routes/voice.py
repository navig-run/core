"""Voice API routes — the desktop STT / TTS / wake surface.

Routes: /api/voice/transcribe, /api/voice/synthesize, /api/voice/poll_wake, /api/voice/events
(`/api/command` was removed — it was an unauthenticated agent endpoint; commands go through
the authed /llm/chat now.)

Design note:
    ``PENDING_WAKES`` lives at module level and has **no** aiohttp dependency so
    that ``wake_word.py`` can do ``from navig.gateway.routes.voice import PENDING_WAKES``
    without aiohttp being installed.  All aiohttp-requiring helpers are imported
    lazily inside each handler closure, and any ``RuntimeError`` for missing
    aiohttp is raised only when a handler is actually invoked.

    The same rule applies to the **navig-audio plugin**: ``WakeWordDetection`` is
    used here only to annotate ``PENDING_WAKES``, so it is imported under
    ``TYPE_CHECKING`` (this module has postponed annotations — the annotation is
    never evaluated at runtime). A module-level ``from navig.voice.wake_word import
    …`` made this module — and therefore ``PENDING_WAKES`` — unimportable without
    navig-audio, which also closed an import cycle: navig_audio.voice.wake_word →
    navig.gateway.routes.voice → navig.voice.wake_word → navig_audio.voice.wake_word.
"""

from __future__ import annotations

import base64
import tempfile
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from navig.gateway.server import NavigGateway  # noqa: F401
    from navig.voice.wake_word import WakeWordDetection  # noqa: F401

from navig.debug_logger import get_debug_logger

logger = get_debug_logger()

# ---------------------------------------------------------------------------
# Global queue — importable WITHOUT aiohttp (used by wake_word._notify_bridge)
# ---------------------------------------------------------------------------
PENDING_WAKES: deque[WakeWordDetection] = deque(maxlen=10)


# ---------------------------------------------------------------------------
# Lazy helpers — resolved once on first handler invocation
# ---------------------------------------------------------------------------


def _refuse_untrusted(r, gw):  # noqa: ANN001, ANN202
    """403 unless the caller is this machine's own client or holds the gateway token.

    These routes used to answer anyone: a website could fire a ``text/plain`` POST at
    ``127.0.0.1`` (a CORS "simple" request needs no preflight) and spend the operator's
    TTS credits, and a relayed/tunneled request reached them too. The rule is the deck's
    local-desktop rule — loopback, and a browser Origin that is this machine's UI or an
    installed extension, never a website — plus the gateway bearer token for a remote
    caller. Echo's Rust bridge is local and sends no Origin, so it is unaffected.
    """
    from navig.gateway.deck.auth import is_trusted_local_caller  # noqa: PLC0415

    if is_trusted_local_caller(r):
        return None
    _, json_error_response, require_bearer_auth = _route_helpers()
    if gw is not None and require_bearer_auth(r, gw) is None:
        return None
    return json_error_response(
        "Voice routes accept only this machine's NAVIG apps or the gateway token",
        status=403,
        code="forbidden",
    )


def _route_helpers():
    """Return (json_ok, json_error_response, require_bearer_auth) lazily."""
    from navig.gateway.routes.common import (  # noqa: PLC0415
        json_error_response,
        json_ok,
        require_bearer_auth,
    )

    return json_ok, json_error_response, require_bearer_auth


# ---------------------------------------------------------------------------
# Route registration
# ---------------------------------------------------------------------------


def register(app, gateway):
    # The desktop STT/TTS + wake surface for the voice bridge. `/api/command`
    # (route a transcript through the agent) is deliberately NOT mounted: it was an
    # UNAUTHENTICATED agent endpoint, and the deck / Anchor / Echo all route commands
    # through the authed `/llm/chat` now — that is the one command path.
    app.router.add_post("/api/voice/transcribe", _transcribe(gateway))
    app.router.add_post("/api/voice/synthesize", _synthesize(gateway))
    app.router.add_get("/api/voice/poll_wake", _poll_wake(gateway))
    app.router.add_get("/api/voice/events", _events(gateway))


_AUDIO_SUFFIXES = {
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/flac": ".flac",
}
_KNOWN_EXTS = {".webm", ".ogg", ".oga", ".wav", ".mp3", ".m4a", ".mp4", ".flac"}


def _audio_suffix(filename: str | None, content_type: str | None) -> str:
    """The real container of an uploaded clip: its file name, else its MIME type."""
    ext = Path(filename or "").suffix.lower()
    if ext in _KNOWN_EXTS:
        return ext
    mime = (content_type or "").split(";")[0].strip().lower()
    return _AUDIO_SUFFIXES.get(mime, "")


def _transcribe(gw):
    async def h(r):  # type: aiohttp.web.Request  # noqa: ANN001
        denied = _refuse_untrusted(r, gw)
        if denied is not None:
            return denied
        reader = await r.multipart()
        audio_bytes = None
        is_voice = False
        audio_suffix = ""

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "audio":
                audio_suffix = _audio_suffix(part.filename, part.headers.get("Content-Type"))
                audio_bytes = await part.read()
            elif part.name == "is_voice":
                val = await part.read()
                is_voice = val.decode("utf-8").strip().lower() == "true"

        if not audio_bytes:
            _, json_error_response, _ = _route_helpers()
            return json_error_response("Missing audio part", status=400, code="bad_request")

        # Write bytes to a temp file; STT.transcribe() requires a Path.
        tmp_path: Path | None = None
        try:
            # The container decides how the engine decodes the bytes: Echo records
            # WebM and sent is_voice=true, so it was saved as .oga (and as .wav
            # without the flag) — a mislabelled file the engines decode badly.
            suffix = audio_suffix or (".oga" if is_voice else ".wav")
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(audio_bytes)
                tmp_path = Path(tmp.name)

            from navig.voice.stt import get_stt  # noqa: PLC0415

            stt = get_stt()
            json_ok, json_error_response, _ = _route_helpers()
            result = await stt.transcribe(tmp_path, is_voice=is_voice)
            if not result.success:
                return json_error_response(
                    "Transcription failed",
                    details={"error": result.error},
                    status=500,
                    code="transcription_error",
                )
            return json_ok(
                {
                    "text": result.text or "",
                    "confidence": result.confidence or 1.0,
                    "provider": (
                        result.provider.value if result.provider else stt.config.provider.value
                    ),
                }
            )
        except ImportError:
            # `navig.voice.stt` is a shim over the navig-audio plugin; without it the
            # import raises. Degrade to an actionable 503, not a cryptic 500.
            _, json_error_response, _ = _route_helpers()
            return json_error_response(
                "Speech-to-text needs the navig-audio plugin",
                details={"install": "navig store install pip:navig-audio"},
                status=503,
                code="plugin_required",
            )
        except Exception as e:
            logger.exception("Transcribe failed")
            _, json_error_response, _ = _route_helpers()
            return json_error_response(
                "Transcription failed",
                details={"error": str(e)},
                status=500,
                code="transcription_error",
            )
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass  # best-effort cleanup

    return h


def _synthesize(gw):
    async def h(r):  # type: aiohttp.web.Request
        denied = _refuse_untrusted(r, gw)
        if denied is not None:
            return denied
        try:
            data = await r.json()
        except Exception:  # noqa: BLE001 — malformed JSON is a 400, not a 500
            data = None
        if not isinstance(data, dict):
            _, json_error_response, _ = _route_helpers()
            return json_error_response("Body must be a JSON object", status=400, code="bad_request")
        text = data.get("text")
        if not text:
            _, json_error_response, _ = _route_helpers()
            return json_error_response("Missing 'text'", status=400, code="bad_request")

        try:
            # The real package, like the deck route: `navig.voice.catalog`'s shim
            # populates its attributes dynamically, so nothing can verify the names
            # statically (check_module_attrs flags them). Both raise ImportError
            # without the plugin — the 503 below is unchanged.
            from navig_audio.voice import catalog as vc  # noqa: PLC0415

            from navig.voice.tts import get_tts  # noqa: PLC0415

            json_ok, json_error_response, _ = _route_helpers()
            # The voice policy decides HERE, server-side — this endpoint used to ignore
            # it and always sent text to the default cloud engine, so `offline` still
            # burned the operator's text out through Edge. Now: route() resolves the
            # provider (offline → on-device only, else a 422 naming why), and the chosen
            # provider is PINNED into synthesize() — no default fallback chain behind it.
            try:
                requested = vc.parse_provider(data.get("provider"))
                chosen = vc.route(requested, _voice_policy())
            except vc.RoutingError as exc:
                return json_error_response(str(exc), status=422, code="provider_unavailable")
            tts = get_tts()
            result = await tts.synthesize(text, provider=chosen.provider)
            if not result.success or not result.audio_path:
                return json_error_response(
                    "TTS returned no audio",
                    details={"error": result.error},
                    status=500,
                    code="tts_error",
                )

            with open(result.audio_path, "rb") as f:
                b64 = base64.b64encode(f.read()).decode("utf-8")

            return json_ok(
                {
                    "audio_b64": b64,
                    "provider": (
                        result.provider.value if result.provider else chosen.provider.value
                    ),
                    # The real container of audio_b64: "wav" from the on-device engine,
                    # "mp3" everywhere else — a caller must not have to guess.
                    "format": getattr(result, "format", "mp3") or "mp3",
                }
            )
        except ImportError:
            # `navig.voice.tts` is a shim over the navig-audio plugin (see _transcribe).
            _, json_error_response, _ = _route_helpers()
            return json_error_response(
                "Text-to-speech needs the navig-audio plugin",
                details={"install": "navig store install pip:navig-audio"},
                status=503,
                code="plugin_required",
            )
        except Exception as e:
            logger.exception("Synthesize failed")
            _, json_error_response, _ = _route_helpers()
            return json_error_response(
                "Synthesis failed", details={"error": str(e)}, status=500, code="tts_error"
            )

    return h


def _voice_policy() -> str:
    """The operator's ``voice.policy`` (``auto`` when absent or unrecognised).

    Read with ``get_live`` — this route runs inside the long-lived daemon, and a
    privacy switch the operator flips from a terminal must bite without a restart.
    """
    from navig.config import get_config_manager

    pol = str(get_config_manager().get_live("voice.policy", "auto") or "auto").strip().lower()
    return pol if pol in ("auto", "free", "premium", "offline") else "auto"


def _poll_wake(gw):
    async def h(r):  # type: aiohttp.web.Request
        denied = _refuse_untrusted(r, gw)
        if denied is not None:
            return denied
        json_ok, _, _ = _route_helpers()
        # Pop the oldest wake if any
        if PENDING_WAKES:
            wake = PENDING_WAKES.popleft()
            return json_ok(
                {
                    "keyword": wake.keyword,
                    "score": wake.score,
                    "timestamp": wake.timestamp,
                }
            )
        else:
            # 404 means no wake event pending this poll
            from navig.gateway.routes.common import _get_web  # noqa: PLC0415

            return _get_web().json_response({"status": "no_event"}, status=404)

    return h


class _SSEClient:
    def __init__(self):
        import asyncio

        self.queue = asyncio.Queue()

    async def send(self, data: str) -> None:
        await self.queue.put(data)


def _events(gw):
    async def h(r):  # type: aiohttp.web.Request
        import asyncio
        import json

        from navig.gateway.routes.common import _get_web  # noqa: PLC0415

        denied = _refuse_untrusted(r, gw)
        if denied is not None:
            return denied
        _web = _get_web()
        # CORS headers added pre-prepare() because StreamResponse flushes
        # headers on prepare(), before the middleware can patch them. Uses
        # the same allowlist as the rest of the gateway via cors_headers_for.
        from navig.gateway.middleware import cors_headers_for  # noqa: PLC0415
        response = _web.StreamResponse(
            status=200,
            reason="OK",
            headers={
                "Content-Type": "text/event-stream",
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                **cors_headers_for(r),
            },
        )
        await response.prepare(r)

        client = _SSEClient()
        event_bridge = getattr(gw, "event_bridge", None)

        if event_bridge:
            from navig.event_bridge import SubscriptionFilter

            filt = SubscriptionFilter(topics={"voice.session.*"})
            event_bridge.register_client(client, filt)
        else:
            logger.warning("EventBridge not available on gateway")

        try:
            while True:
                if event_bridge:
                    msg = await client.queue.get()
                    try:
                        parsed = json.loads(msg)
                        if "params" in parsed and "data" in parsed["params"]:
                            data_block = parsed["params"]["data"]
                            sse_msg = f"data: {json.dumps(data_block)}\n\n"
                            await response.write(sse_msg.encode("utf-8"))
                    except Exception as e:
                        logger.debug("Failed to process SSE message: %s", e)
                else:
                    await asyncio.sleep(10)
                    await response.write(b": keepalive\n\n")

        except asyncio.CancelledError:
            pass  # task cancelled; expected during shutdown
        except Exception as e:
            logger.error("SSE connection error: %s", e)
        finally:
            if event_bridge:
                event_bridge.unregister_client(client)

        return response

    return h
