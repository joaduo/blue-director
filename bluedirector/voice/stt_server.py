"""Shared STT service — public entrypoint and compatibility surface.

One mlx-whisper model for every voice stack, plus the silero-VAD
silence gate and (when ``stt.speaker_ref`` is configured) the
ECAPA-TDNN speaker verifier. Runs as its own process (``bluedirector
voice stt --port N``); the per-env voice servers POST raw f32le audio
instead of loading models in-process, so dev and beta share a single
copy of each model in RAM.

The implementation is split by responsibility:

- ``whisper_engine.py`` — ``WhisperEngine``: lazy model use, the idle
  reaper and unload semantics;
- ``stt_batch.py`` — ``POST /transcribe`` + ``POST /detect-speech``:
  upload intake, decode, the VAD gate and the ``trace`` record;
- ``stt_settings.py`` — ``GET``/``PATCH /settings`` +
  ``POST /settings/save``;
- ``stt_app.py`` — ``create_stt_app()``: lifespan, auth middleware,
  routes, shutdown; the production ``api`` lives there;
- ``streaming/`` — the ``WS /stream`` pipeline.

This module only re-exports the historical import surface (``api``,
``WhisperEngine``, the env-var names) and owns the
``python -m bluedirector.voice.stt_server`` startup.
"""

import os

import typer
import uvicorn

from ..log_setup import service_log_config
from . import config
from .stt_app import (
    DEFAULT_IDLE_TIMEOUT_S,
    STT_IDLE_ENV_VAR,
    STT_MODEL_ENV_VAR,
    api,
    create_stt_app,
)
from .whisper_engine import WhisperEngine

__all__ = [
    "DEFAULT_IDLE_TIMEOUT_S",
    "STT_IDLE_ENV_VAR",
    "STT_MODEL_ENV_VAR",
    "WhisperEngine",
    "api",
    "create_stt_app",
    "main",
]


def main() -> None:
    """``python -m bluedirector.voice.stt_server`` — dev convenience; the
    stacks launch it through ``bluedirector voice stt``."""
    host = os.environ.get("BLUEBUTTON_STT_HOST", config.DEFAULT_HOST)
    port = int(os.environ.get("BLUEBUTTON_STT_PORT", "8773"))
    typer.echo(f"shared stt service on http://{host}:{port}")
    uvicorn.run(
        api, host=host, port=port, log_config=service_log_config()
    )


if __name__ == "__main__":
    main()
