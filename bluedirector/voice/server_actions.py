"""Request policy for the voice satellite — the behavior behind the
``server.py`` endpoints: recording start/stop/toggle + status, speak
verbs, the last-reply repeat, the ``/transcribe`` director delegate,
the config hot-reload subset and the ``/button`` action dispatch
(browser vs macOS capture routing, the 300 ms toggle debounce, the
conflict responses).

Everything takes the typed ``VoiceRuntime`` and raises
``HTTPException`` for the endpoint contract — ``server.py`` stays
thin delegation.
"""

import logging
import os
from datetime import datetime
from typing import Optional

import httpx
from fastapi import HTTPException, Response

from . import config
from .recorder import AlreadyRecording, NotRecording
from .server_runtime import VoiceRuntime, canonical_button_mode

logger = logging.getLogger(__name__)

DEBOUNCE_SECONDS = 0.3

BUTTON_ACTIONS = {
    "toggle", "press", "release", "stop_speaking", "repeat",
    "reload_config",
}


# ------------------------------------------------------------------
# recording


def emit_recording_state(rt: VoiceRuntime, recording: bool) -> None:
    rt.bus_client.emit(
        "voice.recording_state", recording=recording
    )


def start_recording(rt: VoiceRuntime, beep_event: str = "start") -> dict:
    try:
        path = rt.recorder.start()
    except AlreadyRecording:
        logger.info(
            "start ignored: already recording (%s)", rt.recorder.file
        )
        raise HTTPException(409, "already recording")
    logger.info("recording STARTED -> %s", path)
    emit_recording_state(rt, True)
    rt.speaker.beep(beep_event)
    return {"recording": True, "file": str(path)}


def stop_recording(rt: VoiceRuntime, beep_event: str = "stop") -> dict:
    try:
        path = rt.recorder.stop()
    except NotRecording:
        logger.info("stop ignored: not recording")
        raise HTTPException(409, "not recording")
    logger.info("recording STOPPED -> %s", path)
    emit_recording_state(rt, False)
    rt.latency.clear()
    rt.latency.mark("turn_end")
    rt.speaker.beep(beep_event)
    transcript, language = rt.pipeline.transcribe_and_speak(path)
    return {
        "recording": False,
        "file": str(path),
        "transcript": transcript,
        "language": language,
    }


def toggle_recording(rt: VoiceRuntime) -> dict:
    now = datetime.now()
    last = rt.last_toggle_at
    if (
        last is not None
        and (now - last).total_seconds() < DEBOUNCE_SECONDS
    ):
        logger.info("toggle ignored (debounce, still recording=%s)",
                    rt.recorder.recording)
        raise HTTPException(429, "toggle ignored (debounce)")
    rt.last_toggle_at = now
    if rt.recorder.recording:
        return stop_recording(rt)
    return start_recording(rt)


def recording_status(rt: VoiceRuntime) -> dict:
    recorder = rt.recorder
    segments, partial = rt.segmenter.status_snapshot()
    return {
        "recording": recorder.recording,
        "file": str(recorder.file) if recorder.file else None,
        "started_at": (
            recorder.started_at.isoformat() if recorder.started_at else None
        ),
        "segments": segments,
        "partial_transcript": partial,
    }


# ------------------------------------------------------------------
# speak


def speak_text(
    rt: VoiceRuntime, text: str, language: Optional[str]
) -> dict:
    if not rt.speaker.speak(text, language):
        raise HTTPException(503, "TTS disabled or empty text")
    return {"speaking": True, "chars": len(text)}


def stop_speaking(rt: VoiceRuntime) -> dict:
    rt.pipeline.cancel_agent()  # also drop pending LLM->TTS chunks
    rt.speaker.stop()
    return {"speaking": False}


def speak_status(rt: VoiceRuntime) -> dict:
    speaker = rt.speaker
    return {"speaking": speaker.speaking, "queued": speaker.queued}


def repeat_last_reply(rt: VoiceRuntime) -> dict:
    """Re-speak the last agent reply; a button can hit this to recall
    where the conversation left off."""
    speaker = rt.speaker
    pipeline = rt.pipeline
    last = pipeline.last_agent_reply or pipeline.fetch_last_reply()
    if not last:
        raise HTTPException(404, "no agent reply yet")
    text, language, cache_key = last
    speaker.stop()
    speaker.beep("repeat")
    if not (
        speaker.replay(cache_key)
        or speaker.speak(text, language, cache_key=cache_key)
    ):
        raise HTTPException(503, "TTS disabled")
    return {"speaking": True, "text": text}


# ------------------------------------------------------------------
# /transcribe delegate


def forward_transcribe(
    rt: VoiceRuntime, data: bytes, query_params
) -> Response:
    """Compatibility delegate — the canonical uploaded-take endpoint
    is the director's ``POST /transcribe`` now (``/agent/transcribe``
    from clients). This satellite just forwards the blob and the
    query string (``forward``/``client_id``/``conversation``/
    ``language``/``origin``) and relays status + body."""
    agent = rt.agent
    if not agent.enabled:
        raise HTTPException(503, "agent disabled")
    if not data:
        raise HTTPException(422, "empty audio")
    headers = {"Content-Type": "application/octet-stream"}
    if agent.token:
        headers["Authorization"] = f"Bearer {agent.token}"
    try:
        resp = httpx.post(
            f"{agent.url}/transcribe",
            content=data,
            params=query_params,
            headers=headers,
            timeout=agent.timeout,
        )
    except httpx.HTTPError as e:
        raise HTTPException(502, f"director unreachable: {e}")
    return Response(
        resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type"),
    )


# ------------------------------------------------------------------
# config hot-reload


def apply_runtime_config(rt: VoiceRuntime, cfg: dict) -> "list[str]":
    """Apply the hot-reloadable subset of config.yaml: `beeps`,
    `button.mode`, and scalar fields the components read at call
    time. Device, VAD and STT-service-side keys (the service's model,
    idle timeout and vad_filter* gate) need a restart."""
    applied = []
    for section in (
        _apply_beeps,
        _apply_button_mode,
        _apply_tts,
        _apply_stt,
        _apply_agent,
        _apply_recordings,
    ):
        key = section(rt, cfg)
        if key:
            applied.append(key)
    return applied


def _apply_beeps(rt: VoiceRuntime, cfg: dict) -> Optional[str]:
    rt.speaker.set_beeps(cfg.get("beeps"))
    return "beeps"


def _apply_button_mode(rt: VoiceRuntime, cfg: dict) -> Optional[str]:
    raw = (cfg.get("button") or {}).get("mode", "auto")
    mode = canonical_button_mode(raw)
    if mode is not None:
        rt.button_mode = mode
        return "button.mode"
    if raw != rt.button_mode:
        logger.warning(
            "unknown button.mode %r — keeping %r",
            raw, rt.button_mode,
        )
    return None


def _apply_tts(rt: VoiceRuntime, cfg: dict) -> Optional[str]:
    tts = cfg.get("tts") or {}
    spk = rt.speaker
    spk.enabled = tts.get("enabled", spk.enabled)
    if tts.get("language"):
        spk.language = tts["language"]
    if "echo" in tts:
        spk.echo = bool(tts["echo"])
    if tts.get("say_voice") is not None:
        spk.say_voice = tts["say_voice"]
    rt.pipeline.lang_detect.configure(tts.get("language_detection"))
    return "tts"


def _apply_stt(rt: VoiceRuntime, cfg: dict) -> Optional[str]:
    stt = cfg.get("stt") or {}
    tr = rt.transcriber
    tr.enabled = stt.get("enabled", tr.enabled)
    tr.language = stt.get("language") or None
    stt_url_env = os.environ.get(config.STT_URL_ENV_VAR)
    if stt_url_env:
        tr.service_url = stt_url_env.rstrip("/")
    elif stt.get("service_url"):
        tr.service_url = stt["service_url"].rstrip("/")
    tr.set_prompt_cfg(stt.get("initial_prompt"), stt.get("vocabulary"))
    # The vad_filter* gate lives in the shared STT service now — its
    # scalars are service-side, not hot-reloadable from here.
    return "stt"


def _apply_agent(rt: VoiceRuntime, cfg: dict) -> Optional[str]:
    ag = cfg.get("agent") or {}
    agent = rt.agent
    agent.enabled = ag.get("enabled", agent.enabled)
    agent_url_env = os.environ.get(config.AGENT_URL_ENV_VAR)
    if agent_url_env:
        agent.url = agent_url_env.rstrip("/")
    elif ag.get("url"):
        agent.url = ag["url"].rstrip("/")
    if ag.get("timeout_s") is not None:
        agent.timeout = float(ag["timeout_s"])
    rt.pipeline.speak_all_messages = bool(
        ag.get("speak_all_messages", True)
    )
    return "agent"


def _apply_recordings(rt: VoiceRuntime, cfg: dict) -> Optional[str]:
    rt.recorder.recordings_dir = config.recordings_dir(cfg)
    save = bool(cfg.get("save_recordings", False))
    rt.recorder.save_recordings = save
    rt.pipeline.save_recordings = save
    return "recordings_dir"


# ------------------------------------------------------------------
# /button dispatch


def dispatch_button(rt: VoiceRuntime, action: str) -> dict:
    """Physical-button commands, dispatched by `button.mode`:

    - `auto`/`browser_mic` + a connected web client → `voice.button_press`
      on the secretary bus; the browser records and speaks.
    - `mac_mic_browser_tts` (or no client) → the local recorder; the
      secretary's speech_assign picks who renders the reply — the
      browser when connected, this satellite's speaker otherwise.
    """
    if action not in BUTTON_ACTIONS:
        raise HTTPException(400, f"unknown action {action!r}")
    clients = rt.bus_client.web_clients

    if action == "reload_config":
        return _button_reload(rt)
    if action == "stop_speaking":
        return _button_stop_speaking(rt, clients)
    if action == "repeat":
        return _button_repeat(rt, clients)
    return _route_capture(rt, action, clients)


def _button_reload(rt: VoiceRuntime) -> dict:
    applied = apply_runtime_config(rt, config.load_config())
    logger.info("config reloaded: %s", ", ".join(applied))
    rt.speaker.beep("reload")
    return {"action": "reload_config", "applied": applied}


def _button_stop_speaking(rt: VoiceRuntime, clients: int) -> dict:
    rt.pipeline.cancel_agent()
    rt.speaker.stop()
    rt.speaker.beep("stop_speaking")
    if clients:
        rt.bus_client.emit("voice.speak_stop")
    return {"action": "stop_speaking", "clients": clients}


def _button_repeat(rt: VoiceRuntime, clients: int) -> dict:
    if clients:
        rt.bus_client.emit("voice.speak_repeat")
        return {"action": "repeat", "path": "browser", "clients": clients}
    return repeat_last_reply(rt)


def _route_capture(rt: VoiceRuntime, action: str, clients: int) -> dict:
    """toggle / press / release — pick the capture path: the browser
    (over the bus) when the mode wants it and a client is connected,
    the local recorder otherwise. The path picked at ``press`` sticks
    until the matching ``release``."""
    wants_browser = rt.button_mode != "mac_mic_browser_tts"
    use_browser = wants_browser and clients > 0
    if action == "press":
        rt.button_path = "browser" if use_browser else "mac"
    elif action == "release" and rt.button_path:
        use_browser = rt.button_path == "browser"
        rt.button_path = None

    if use_browser:
        rt.bus_client.emit("voice.button_press", action=action)
        return {"action": action, "path": "browser", "clients": clients}

    # macOS path; distinct beep when a browser take was wanted
    if wants_browser and not clients:
        rt.speaker.beep("no_client")
    if action == "release" or (
        action == "toggle" and rt.recorder.recording
    ):
        return stop_recording(
            rt, "release" if action == "release" else "stop"
        )
    return start_recording(
        rt, "press" if action == "press" else "start"
    )
