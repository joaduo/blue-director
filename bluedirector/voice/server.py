"""FastAPI voice server (:8765) — recording, STT, TTS endpoints.

Runtime construction and wiring live in ``server_runtime.py`` (one
typed ``VoiceRuntime`` mounted as ``api.state.runtime``); the request
policy lives in ``server_actions.py``. This module is the HTTP
surface: lifespan, middleware, endpoint definitions, delegation.
"""

from contextlib import asynccontextmanager
from typing import Optional

from fastapi import (
    Body,
    FastAPI,
    Request,
)
from pydantic import BaseModel

from .. import auth as authmod
from ..net_access import (
    VOICE_ALLOW_ORIGIN_ENV_VAR,
    AuthGate,
    OriginGate,
)
from . import config, server_actions
from .server_runtime import build_runtime


@asynccontextmanager
async def lifespan(app: FastAPI):
    rt = build_runtime(
        own_token=_AUTH["tokens"][0] if _AUTH["tokens"] else None
    )
    app.state.runtime = rt
    rt.warmup()
    yield
    rt.shutdown()


api = FastAPI(title="bluebutton voice server", lifespan=lifespan)
api.add_middleware(OriginGate, env_var=VOICE_ALLOW_ORIGIN_ENV_VAR)
_AUTH = authmod.gate_kwargs(config.load_config)
api.add_middleware(AuthGate, **_AUTH)


@api.post("/recording/start")
def start_recording():
    return server_actions.start_recording(api.state.runtime)


@api.post("/recording/stop")
def stop_recording():
    return server_actions.stop_recording(api.state.runtime)


@api.post("/recording/toggle")
def toggle_recording():
    return server_actions.toggle_recording(api.state.runtime)


@api.get("/recording/status")
def recording_status():
    return server_actions.recording_status(api.state.runtime)


class SpeakRequest(BaseModel):
    text: str
    language: Optional[str] = None


@api.post("/speak")
def speak_text(req: SpeakRequest):
    return server_actions.speak_text(
        api.state.runtime, req.text, req.language
    )


@api.post("/speak/stop")
def stop_speaking():
    return server_actions.stop_speaking(api.state.runtime)


@api.get("/speak/status")
def speak_status():
    return server_actions.speak_status(api.state.runtime)


@api.post("/speak/repeat")
def speak_repeat():
    """Re-speak the last agent reply; a button can hit this to recall
    where the conversation left off."""
    return server_actions.repeat_last_reply(api.state.runtime)


@api.post("/transcribe")
def transcribe_upload(
    request: Request,
    data: bytes = Body(default=b""),
):
    """Compatibility delegate — the canonical uploaded-take endpoint
    is the director's ``POST /transcribe`` now (``/agent/transcribe``
    from clients). This satellite just forwards the blob and the
    query string (``forward``/``client_id``/``conversation``/
    ``language``/``origin``) and relays status + body."""
    return server_actions.forward_transcribe(
        api.state.runtime, data, request.query_params
    )


class ButtonRequest(BaseModel):
    action: str = "toggle"


@api.post("/button")
def button_action(req: ButtonRequest):
    """HTTP entry point for physical-button commands.

    Dispatches by `button.mode` (see ``server_actions.dispatch_button``):
    - `auto`/`browser_mic` + a connected web client → `voice.button_press`
      on the secretary bus; the browser records and speaks.
    - `mac_mic_browser_tts` (or no client) → the local recorder; the
      secretary's speech_assign picks who renders the reply — the
      browser when connected, this satellite's speaker otherwise.
    """
    return server_actions.dispatch_button(api.state.runtime, req.action)


@api.get("/health")
def health():
    return {"ok": True}


@api.get("/auth/check")
def auth_check():
    """Protected probe — reaching it proves the presented credentials
    passed the AuthGate (unlike `/health`, which is public)."""
    return {"ok": True}
