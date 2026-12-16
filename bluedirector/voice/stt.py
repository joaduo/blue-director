"""Transcriber: batch STT against the shared STT service
(``stt.service_url``, required) — a pure service client. The
local-STT-vs-Groq routing decision lives in the director's take
path (``bluedirector.take_intake`` + ``bluedirector.groq_stt``); the voice
satellite this module also serves is service-only."""

import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

import httpx
import numpy as np
import soundfile as sf

from . import config

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"
DEFAULT_VOCABULARY = ["Devin", "Claude", "Blue Secretary"]
DEFAULT_REMOTE_TIMEOUT_S = 180.0
DEFAULT_DETECT_TIMEOUT_S = 15.0


#: Result of a successful transcription: transcript text, detected
#: language (or None) and the STT service's VAD report (or None when
#: the silence gate did not run — disabled or backend unavailable).
Result = tuple[str, Optional[str], Optional[dict]]

#: Optional out-param of the transcribe* methods: a caller-supplied
#: dict the call fills with the STT trace — ``engine``
#: (``stt-service``), the service's own trace block (model, VAD gate
#: parameters), the exact ``prompt`` and ``language_hint`` sent and
#: ``timing_ms`` — or ``error`` when the call failed (a caller that
#: falls back to cloud stamps ``fallback_from`` + ``primary_error``
#: itself). Saved uploaded takes persist it in their sidecar.
Trace = Optional[dict]


class Transcriber:
    """Batch STT: the shared STT service (stt.service_url — required;
    there is no in-process whisper here). No cloud fallback in this
    client — that routing belongs to the director's ``TakeIntake``.

    The service's own VAD gate filters every take it accepts; its
    report — ``speech_detected``/``speech_ms``/``total_ms``/
    ``segments`` — comes back in the transcription result so the
    upload path can pass it through. A take the gate rejects returns
    ``("", None, report)``.
    """

    def __init__(self, cfg: dict) -> None:
        self.enabled = cfg.get("enabled", True)
        self.language = cfg.get("language") or None
        self.service_url = (
            os.environ.get(config.STT_URL_ENV_VAR)
            or cfg.get("service_url")
            or ""
        ).rstrip("/")
        if self.enabled and not self.service_url:
            logger.warning(
                "stt.service_url unset — the voice server carries no "
                "local whisper any more; transcriptions will fail"
            )
        self.remote_timeout_s = float(
            cfg.get("timeout_s", DEFAULT_REMOTE_TIMEOUT_S)
        )
        #: The detection-only preflight is deliberately small — a
        #: caller should never wait on it longer than this.
        self.detect_timeout_s = float(
            cfg.get("detect_timeout_s", DEFAULT_DETECT_TIMEOUT_S)
        )
        #: STT service access token — set by the server lifespan from
        #: the PortKeeper grant (None → unauthenticated, dev mode).
        self.service_token: "str | None" = None
        self.set_prompt_cfg(
            cfg.get("initial_prompt"), cfg.get("vocabulary")
        )

    def set_prompt_cfg(
        self,
        initial_prompt: Optional[str],
        vocabulary: "Optional[list[str]]",
    ) -> None:
        """(Re)build the base whisper prompt — initial_prompt prose +
        vocabulary terms. ``vocabulary=None`` (key absent) uses
        DEFAULT_VOCABULARY; any list — including ``[]`` — replaces it
        outright, so an empty list plus a custom ``initial_prompt``
        gives full control of the prompt. Called by __init__ and the
        config hot-reload path."""
        if vocabulary is None:
            terms = list(DEFAULT_VOCABULARY)
        else:
            terms = []
            for term in vocabulary:
                if term not in terms:
                    terms.append(term)
        self.base_prompt = " ".join(
            p for p in (initial_prompt, ", ".join(terms)) if p
        ).strip()

    def _compose_prompt(self, prompt: Optional[str]) -> Optional[str]:
        """Caller prompt (e.g. VAD segment history) on top of the
        base; a caller that passes nothing gets the base."""
        return " ".join(
            p for p in (self.base_prompt, prompt) if p
        ).strip() or None

    def warmup(self) -> None:
        """Warm the shared STT service with a silence take in a
        background thread (a cold service loads whisper + the VAD gate
        on that first call)."""
        if not self.enabled:
            return
        threading.Thread(target=self._warmup, daemon=True).start()

    def _warmup(self) -> None:
        try:
            silence = np.zeros(config.SAMPLE_RATE, dtype=np.float32)
            self._transcribe_remote(silence)
            logger.info("STT service ready: %s", self.service_url)
        except Exception:
            logger.exception("STT warmup failed")

    _REPORT_KEYS = (
        "speech_detected", "speech_ms", "total_ms", "segments"
    )

    def _transcribe_remote(
        self,
        audio,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        trace: Trace = None,
    ) -> Result:
        """Shared STT service call on a decoded f32le array —
        ``_post_transcribe`` with the raw contract body."""
        return self._post_transcribe(
            np.asarray(audio, dtype=np.float32).tobytes(),
            "application/octet-stream",
            language=language,
            prompt=prompt,
            trace=trace,
        )

    def _post_transcribe(
        self,
        body: bytes,
        content_type: str,
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        trace: Trace = None,
    ) -> Result:
        """POST ``/transcribe``: verbatim body + language/prompt query
        params. Returns ``(text, language,
        report)`` — the report carries the service-side VAD gate's
        verdict (None when it did not run). Raises on transport/HTTP
        failure — the callers route that to the configured fallback."""
        if not self.service_url:
            raise RuntimeError(
                "stt.service_url is not configured — the shared STT "
                "service is required"
            )
        params = {}
        lang = language or self.language
        if lang:
            params["language"] = lang
        if prompt:
            params["prompt"] = prompt
        headers = {"Content-Type": content_type}
        if self.service_token:
            headers["Authorization"] = f"Bearer {self.service_token}"
        t0 = time.perf_counter()
        resp = httpx.post(
            f"{self.service_url}/transcribe",
            params=params,
            content=body,
            headers=headers,
            timeout=self.remote_timeout_s,
        )
        resp.raise_for_status()
        payload = resp.json()
        if trace is not None:
            svc = payload.get("trace")
            if isinstance(svc, dict):
                trace.update(svc)
            trace.setdefault("engine", "stt-service")
            trace.setdefault("prompt", prompt or None)
            trace.setdefault("language_hint", lang or None)
            trace["service_url"] = self.service_url
            trace.setdefault("timing_ms", {})
            trace["timing_ms"]["roundtrip"] = round(
                (time.perf_counter() - t0) * 1000
            )
        report = {
            k: payload[k] for k in self._REPORT_KEYS if k in payload
        } or None
        return (
            payload["text"].strip(),
            payload.get("language"),
            report,
        )

    def detect_speech(
        self,
        audio,
        content_type: Optional[str] = None,
    ) -> "Optional[dict]":
        """Speech preflight through the shared STT service's
        ``/detect-speech`` — the VAD gate's report
        (``speech_detected``/``speech_ms``/``total_ms``/``segments``)
        without paying for Whisper.

        ``audio`` is either a decoded f32le array or the raw upload
        blob (bytes) — the service decodes containers itself, so a
        forwarded take is posted verbatim. ``content_type`` rides the
        request so the service can pick the decode path.

        Returns the report dict, or None when the check is
        inconclusive: the gate didn't run service-side (disabled,
        backend unavailable) or the service predates the endpoint
        (404). Raises on transport/HTTP failure — a dead or broken
        service means the full gate would fail too, so callers
        surface an error instead of assuming speech."""
        if not self.service_url:
            raise RuntimeError(
                "stt.service_url is not configured — the shared STT "
                "service is required"
            )
        if isinstance(audio, np.ndarray):
            body = np.asarray(audio, dtype=np.float32).tobytes()
            ctype = "application/octet-stream"
        else:
            body = bytes(audio)
            ctype = content_type or "application/octet-stream"
        headers = {"Content-Type": ctype}
        if self.service_token:
            headers["Authorization"] = f"Bearer {self.service_token}"
        resp = httpx.post(
            f"{self.service_url}/detect-speech",
            content=body,
            headers=headers,
            timeout=self.detect_timeout_s,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        payload = resp.json()
        if "speech_detected" not in payload:
            return None
        return {
            k: payload[k] for k in self._REPORT_KEYS if k in payload
        }

    def transcribe(
        self,
        wav_path: Path,
        prompt: Optional[str] = None,
        trace: Trace = None,
    ) -> "Optional[Result]":
        """Return ``(transcript, detected-language, vad-report)`` or
        None. ``trace`` — see :data:`Trace`."""
        if not self.enabled:
            return None
        prompt = self._compose_prompt(prompt)
        try:
            audio, _ = sf.read(wav_path, dtype="float32")
            return self._transcribe_remote(
                audio, prompt=prompt, trace=trace
            )
        except Exception as e:
            logger.exception("STT service call failed")
            if trace is not None:
                trace["error"] = repr(e)
            return None

    def transcribe_blob(
        self,
        data: bytes,
        language: Optional[str] = None,
        content_type: Optional[str] = None,
        prompt: Optional[str] = None,
        prompt_override: Optional[str] = None,
        trace: Trace = None,
    ) -> "Optional[Result]":
        """Transcribe an uploaded audio blob (webm/mp4/ogg/wav or raw
        f32le) by posting it VERBATIM — all decode lives in the
        service, so the caller needs no ffmpeg. ``content_type`` is the
        upload's declared type (the service also sniffs container
        magic). ``prompt``/``prompt_override`` work like
        ``transcribe_array``'s."""
        if not self.enabled:
            return None
        prompt = prompt_override or self._compose_prompt(prompt)
        try:
            return self._post_transcribe(
                bytes(data),
                content_type or "application/octet-stream",
                language=language,
                prompt=prompt,
                trace=trace,
            )
        except Exception as e:
            logger.exception("STT service call failed")
            if trace is not None:
                trace["error"] = repr(e)
            return None

    def transcribe_array(
        self,
        audio_f32: "np.ndarray",
        language: Optional[str] = None,
        prompt: Optional[str] = None,
        trace: Trace = None,
        prompt_override: Optional[str] = None,
    ) -> "Optional[Result]":
        """Transcribe a float32 16 kHz mono array (VAD segment).
        ``prompt`` composes on top of the configured base prompt
        (the VAD segment-history caller relies on that); a non-empty
        ``prompt_override`` instead REPLACES the base prompt verbatim
        for this call — per-request overrides like
        ``POST /transcribe?prompt=``. ``trace`` — see :data:`Trace`."""
        if not self.enabled:
            return None
        prompt = prompt_override or self._compose_prompt(prompt)
        try:
            return self._transcribe_remote(
                audio_f32, language=language or self.language,
                prompt=prompt, trace=trace,
            )
        except Exception as e:
            logger.exception("STT service call failed")
            if trace is not None:
                trace["error"] = repr(e)
            return None
