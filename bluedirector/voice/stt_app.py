"""Application construction for the shared STT service.

``create_stt_app()`` assembles the FastAPI app: the ``lifespan``
that loads config, builds the ``SpeechFilter``/``SpeakerVerifier``/
``StreamConfig``/``WhisperEngine`` stack on ``app.state`` and starts
the idle reaper; the ``AuthGate`` middleware; and the route surface —
the batch endpoints (``stt_batch.router``), the settings endpoints
(``stt_settings.router``), the ``WS /stream`` delegate
(``streaming.transport.serve_stream``) and the small service verbs
(``/health``, ``/status``, ``/unload``).

The module-level ``api`` is the production app (uvicorn's
``bluedirector.voice.stt_app:api``); ``stt_server.py`` re-exports it
as the compatibility entrypoint.
"""

import logging
import os
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, WebSocket

from .. import auth as authmod
from ..config import env_name
from ..net_access import AuthGate
from . import config, stt_batch, stt_settings
from .speakerverify import SpeakerVerifier
from .speech_filter import SpeechFilter
from .stt import DEFAULT_MODEL
from .streaming.config import StreamConfig
from .streaming.transport import serve_stream
from .whisper_engine import WhisperEngine

logger = logging.getLogger(__name__)

STT_MODEL_ENV_VAR = "BLUEBUTTON_STT_MODEL"
STT_IDLE_ENV_VAR = "BLUEBUTTON_STT_IDLE_TIMEOUT_S"
DEFAULT_IDLE_TIMEOUT_S = 0.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    cfg = config.load_config()
    logger.info(
        "stt config: %s (env: %s)",
        config.config_file(),
        env_name() or "none",
    )
    stt = cfg.get("stt") or {}
    model = (
        os.environ.get(STT_MODEL_ENV_VAR)
        or stt.get("model")
        or DEFAULT_MODEL
    )
    if model == "groq":
        # Cloud-only is a client-side mode; this service always needs
        # a local whisper model.
        logger.warning(
            "stt.model 'groq' is not a service model — using %s",
            DEFAULT_MODEL,
        )
        model = DEFAULT_MODEL
    idle_spec = os.environ.get(STT_IDLE_ENV_VAR)
    if idle_spec is None:
        idle_spec = stt.get("idle_timeout_s")
    idle_timeout_s = float(
        idle_spec if idle_spec is not None else DEFAULT_IDLE_TIMEOUT_S
    )
    vad_filter = SpeechFilter(stt)
    speaker_verifier = SpeakerVerifier(stt)
    app.state.vad_filter = vad_filter
    app.state.speaker_verifier = speaker_verifier
    app.state.stream_cfg = StreamConfig(stt)
    #: The ``stt.*`` settings as last loaded/saved from config.yaml —
    #: ``GET /settings`` reports them so clients can show dirty state.
    app.state.settings_persisted = stt_settings.persisted_settings(stt)
    #: Test seam — a callable (StreamConfig) -> vad fn injected per
    #: stream; None = the real silero VADIterator.
    app.state.stream_vad_factory = None
    engine = WhisperEngine(
        model=model, idle_timeout_s=idle_timeout_s,
        vad_filter=vad_filter, speaker_verifier=speaker_verifier,
        stt_cfg=stt,
    )
    app.state.engine = engine
    engine.start_reaper()
    vad_filter.warmup()
    speaker_verifier.warmup()
    speaker_spec = stt.get("speaker_ref")
    if speaker_verifier.enabled:
        logger.info(
            "speaker: ref %s (threshold %s) — /stream utterances "
            "get speaker annotations",
            speaker_verifier.ref_path,
            speaker_verifier.threshold,
        )
    elif speaker_spec:
        logger.info(
            "speaker: off — stt.speaker_ref %r did not resolve",
            speaker_spec,
        )
    else:
        logger.info("speaker: off — stt.speaker_ref unset")
    try:
        from .audio import mlx_device_label

        mlx_device = mlx_device_label()
    except Exception:
        mlx_device = "unknown"
    if mlx_device == "cpu":
        logger.warning("mlx device: cpu — whisper will be slow")
    else:
        logger.info("mlx device: %s (stt)", mlx_device)
    logger.info(
        "stt service up — model %s, idle timeout %.0fs%s",
        model,
        idle_timeout_s,
        "" if idle_timeout_s > 0 else " (never unloads)",
    )
    yield
    engine.shutdown()


def create_stt_app() -> FastAPI:
    """The shared STT service's FastAPI app — the auth gate is
    resolved here (not at import), so a test that builds its own app
    sets ``BLUEDIRECTOR_NO_AUTH``/tokens first."""
    app = FastAPI(title="bluebutton shared stt service", lifespan=lifespan)
    # Internal service: Bearer-only gate — the voice servers present
    # the stt-server access token they fetched under their PortKeeper
    # grant.
    app.add_middleware(
        AuthGate, **authmod.gate_kwargs(load_config=None)
    )
    app.include_router(stt_batch.router)
    app.include_router(stt_settings.router)

    @app.websocket("/stream")
    async def transcribe_stream(
        ws: WebSocket,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        codec: Optional[str] = None,
    ):
        """Continuous transcription of a client audio stream —
        EXPERIMENTAL: clients (e.g. test-stt) connect here
        directly; the code stays separable and the endpoint may go
        away again. Binary frames are audio; the server answers JSON
        events: ``ready``, ``start`` (utterance opened),
        ``partial`` (rolling re-transcription of the open utterance),
        ``final`` (utterance closed by the VAD, the length cap, or the
        socket ending) and ``error``. ``?language=``/``?prompt=`` match
        ``/transcribe``.

        ``?codec=`` picks the binary contract: ``pcm``/``f32le``
        (default) is raw f32le 16 kHz mono frames; ``opus`` is one raw
        Opus packet per message, decoded to the same f32le blocks
        before the intake queue (``opus.py`` — opuslib + system
        libopus); an unknown codec gets an ``error`` message + close
        1003. Nothing is stored — events are live-only, delivered
        straight on this socket. Each connection runs its own session
        pipeline (per-client utterance state), so concurrent streams
        never share a session. Auth: the shared ``AuthGate`` —
        ``Authorization: Bearer`` or ``?token=`` (browsers can't set
        WS headers). The implementation lives in ``streaming/`` — this
        endpoint only delegates."""
        await serve_stream(
            ws, app.state,
            language=language, prompt=prompt, codec=codec,
        )

    @app.get("/health")
    def health():
        return {"ok": True, "model_loaded": app.state.engine.loaded}

    @app.get("/status")
    def status():
        engine = app.state.engine
        return {
            "model": engine.model,
            "model_loaded": engine.loaded,
            "idle_timeout_s": engine.idle_timeout_s,
            "idle_seconds": engine.idle_seconds,
        }

    @app.post("/unload")
    def unload():
        """Drop the model immediately (manual RAM release; the next
        take reloads it)."""
        app.state.engine.unload()
        return {"model_loaded": app.state.engine.loaded}

    return app


api = create_stt_app()
