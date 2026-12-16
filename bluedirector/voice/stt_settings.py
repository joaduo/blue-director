"""Live settings endpoints for the shared STT service.

``GET``/``PATCH /settings`` + ``POST /settings/save`` (blue-hud's
settings panel, straight onto this service). The service is SHARED by
every env: a PATCH changes every env's next ``/stream`` connection,
and save writes the shared config.yaml. Only ``/stream`` reads these
keys — the batch ``/transcribe`` path (takes) uses a disjoint set
(``stt.vad_filter_*``, model, language, …), so tuning the stream
never touches takes.
"""

import logging

from fastapi import APIRouter, Body, HTTPException, Request

from . import config
from .streaming.config import STREAM_FIELDS, StreamConfig

logger = logging.getLogger(__name__)

router = APIRouter()

#: Speaker settings: API name -> (``stt.*`` key, type, default).
SPEAKER_FIELDS = {
    "enabled": ("speaker_enabled", bool, True),
    "ref": ("speaker_ref", str, ""),
    "threshold": ("speaker_threshold", float, 0.7),
}


def persisted_settings(stt: dict) -> dict:
    """The panel-managed ``stt.*`` values of a config.yaml dict."""
    speaker = {}
    for name, (key, typ, default) in SPEAKER_FIELDS.items():
        v = stt.get(key)
        speaker[name] = typ(default if v is None else v)
    return {
        "speaker": speaker,
        "stream": StreamConfig(stt).as_settings(),
    }


def effective_settings(state) -> dict:
    v = state.speaker_verifier
    ref_path = getattr(v, "ref_path", None)
    return {
        "speaker": {
            "enabled": bool(getattr(v, "wanted", v.enabled)),
            "ref": getattr(v, "ref_spec", "") or "",
            "threshold": float(v.threshold),
            # Read-only status: verification actually running, and
            # the ref as resolved on the service's home dir (null:
            # unset or not found — the panel flags it).
            "active": bool(v.enabled),
            "ref_path": str(ref_path) if ref_path else None,
        },
        "stream": state.stream_cfg.as_settings(),
    }


def settings_payload(state) -> dict:
    return {
        "effective": effective_settings(state),
        "persisted": state.settings_persisted,
        "shared": True,
    }


def _coerce(section: str, name: str, value, typ, check=None,
            rng: str = ""):
    """Validate one PATCH value; raises HTTP 422 with the reason."""
    where = f"{section}.{name}"
    if typ is bool:
        if not isinstance(value, bool):
            raise HTTPException(422, f"{where} must be a boolean")
        return value
    if typ is str:
        if not isinstance(value, str):
            raise HTTPException(422, f"{where} must be a string")
        return value.strip()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(422, f"{where} must be a number")
    if value != value or value in (float("inf"), float("-inf")):
        raise HTTPException(422, f"{where} must be finite")
    out = int(round(value)) if typ is int else float(value)
    if check is not None and not check(out):
        raise HTTPException(422, f"{where} must be {rng}")
    return out


def validate_patch(body) -> "tuple[dict, dict]":
    if not isinstance(body, dict):
        raise HTTPException(422, "body must be a JSON object")
    extra = set(body) - {"speaker", "stream"}
    if extra:
        raise HTTPException(
            422, f"unknown settings section(s): {sorted(extra)}"
        )
    speaker, stream = {}, {}
    for section, spec, out in (
        ("speaker", SPEAKER_FIELDS, speaker),
        ("stream", STREAM_FIELDS, stream),
    ):
        part = body.get(section)
        if part is None:
            continue
        if not isinstance(part, dict):
            raise HTTPException(422, f"{section} must be an object")
        unknown = set(part) - set(spec)
        if unknown:
            raise HTTPException(
                422, f"unknown {section} setting(s): {sorted(unknown)}"
            )
        for name, value in part.items():
            if section == "speaker":
                typ = spec[name][1]
                check, rng = (
                    (lambda x: 0 <= x <= 1, "between 0 and 1")
                    if name == "threshold" else (None, "")
                )
            else:
                _attr, _key, typ, _default, check, rng = spec[name]
            out[name] = _coerce(section, name, value, typ, check, rng)
    return speaker, stream


@router.get("/settings")
def get_settings(request: Request):
    """``{effective, persisted, shared}`` — the live HUD stream
    settings vs the ``stt.*`` values last loaded from config.yaml."""
    return settings_payload(request.app.state)


@router.patch("/settings")
def patch_settings(request: Request, body=Body(default=None)):
    """Partial ``{speaker?: {enabled, ref, threshold}, stream?:
    {threshold, min_silence_ms, pad_ms, min_speech_ms,
    max_utterance_s, partial_min_s, partial_interval_s,
    word_timestamps}}`` — validated all-or-nothing (422). Speaker
    changes apply on the next classified utterance (mid-stream);
    stream changes apply to the next ``/stream`` connection (the voice
    server reconnects its HUD stream after a PATCH). Ephemeral until
    ``POST /settings/save``; global across envs."""
    state = request.app.state
    speaker, stream = validate_patch(body)
    if speaker:
        v = state.speaker_verifier
        cur = effective_settings(state)["speaker"]
        v.configure(
            speaker.get("ref", cur["ref"]),
            speaker.get("threshold", cur["threshold"]),
            enabled=speaker.get("enabled", cur["enabled"]),
        )
    cfg = state.stream_cfg
    for name, value in stream.items():
        setattr(cfg, STREAM_FIELDS[name][0], value)
    if speaker or stream:
        logger.info(
            "settings: live update speaker=%s stream=%s",
            speaker or "-", stream or "-",
        )
    return settings_payload(state)


@router.post("/settings/save")
def save_settings(request: Request):
    """Persist the effective settings into the shared config.yaml —
    only the panel-managed ``stt.*`` keys are touched (model,
    service_url, the take path's silence-gate keys etc. stay as
    written). The file is rewritten by ``yaml.safe_dump``, so
    hand-written comments in it are lost."""
    state = request.app.state
    eff = effective_settings(state)
    try:
        cfg = config.load_config()
        stt = cfg.get("stt")
        if not isinstance(stt, dict):
            stt = cfg["stt"] = {}
        for name, (key, _typ, _default) in SPEAKER_FIELDS.items():
            stt[key] = eff["speaker"][name]
        if not stt["speaker_ref"]:
            stt.pop("speaker_ref")
        for name, spec in STREAM_FIELDS.items():
            stt[spec[1]] = eff["stream"][name]
        config.save_config(cfg)
    except Exception as e:
        logger.exception("settings: save failed")
        raise HTTPException(500, f"settings save failed: {e}")
    state.settings_persisted = persisted_settings(stt)
    logger.info("settings: saved to %s", config.config_file())
    return settings_payload(state)
