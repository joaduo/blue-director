"""TakeIntake — the director's canonical uploaded-audio intake
(``POST /transcribe``).

Owns the remote-mic path that used to live in the voice server: the
blob lands verbatim (all decode lives in the STT service), the
service's speech preflight, background transcription, turn minting,
prompt submission into the director's own conversation queue, the
closing ``notice`` for takes that produce nothing, and optional take
persistence (``take_store``).

The service object is deliberately thin: ``submit_prompt`` and
``emit`` are callables the server wires in (``_submit_prompt`` /
``EventBus.emit``), so tests can drive the intake without a bus or a
running secretary.
"""

import logging
import threading
from pathlib import Path
from typing import Optional

from . import take_store
from .voice.config import SAMPLE_RATE

logger = logging.getLogger(__name__)

#: The closing notice's shared text — same string the voice server
#: used, so clients keep one message for every dropped take.
DROP_TEXT = "The take had no speech to transcribe."


def stt_client_fields(trace: "Optional[dict]") -> dict:
    """The take's engine identity for clients: ``engine``
    (``stt-service``/``groq``) plus — when the cloud fallback served a
    take the service could not — ``fallback_from``/``primary_error``.
    The client-facing slice of the STT trace that ``transcribe_take``
    (service path) and ``GroqStt`` fill."""
    trace = trace or {}
    return {
        k: trace[k]
        for k in ("engine", "fallback_from", "primary_error")
        if k in trace
    }


class TakeIntake:
    """Uploaded-take orchestration for the director.

    ``transcriber`` is the shared-STT ``Transcriber`` client
    (``bluedirector.voice.stt`` — reused, not reimplemented). With
    ``save_recordings`` on, every uploaded take is persisted under
    ``recordings_dir`` as received — the raw blob plus a JSON sidecar
    (intake metadata, then the STT outcome and trace); the director
    never decodes.
    """

    def __init__(
        self,
        transcriber,
        submit_prompt=None,
        emit=None,
        recordings_dir: "Optional[Path]" = None,
        cloud=None,
        cloud_primary: bool = False,
    ) -> None:
        self.transcriber = transcriber
        #: Groq cloud engine (``bluedirector.groq_stt.GroqStt``, None =
        #: service only) and whether it is the PRIMARY engine
        #: (``stt.model: groq``) or the ``stt.fallback: groq`` safety
        #: net — the director owns this local-vs-cloud routing for
        #: takes; the voice satellite's Transcriber is service-only.
        self.cloud = cloud
        self.cloud_primary = cloud_primary
        #: fn(text, source, turn_id, submitter, conversation, stt=None)
        #: -> dict — the server's ``_submit_prompt``; ``stt`` is the
        #: take's engine identity (``stt_client_fields``), forwarded as
        #: a companion field on the turn's events. Wired at
        #: construction in production, by the test otherwise.
        self.submit_prompt = submit_prompt
        #: fn(type, **payload) — the bus emitter for ``notice`` events.
        self.emit = emit
        self.recordings_dir = recordings_dir
        self.save_recordings = False

    # ------------------------------------------------------ intake
    def save_upload(self, content_type: Optional[str], data: bytes,
                    **meta) -> "Optional[take_store.SavedTake]":
        """Persist the uploaded take when ``save_recordings`` is on
        (None otherwise, or when writing failed). The blob is stored
        as-is — the director never decodes."""
        if not self.save_recordings or self.recordings_dir is None:
            return None
        return take_store.save_upload(
            self.recordings_dir, data,
            content_type=content_type,
            **meta,
        )

    # ------------------------------------------------------ forward
    def preflight(
        self, data: bytes, content_type: Optional[str] = None
    ) -> "Optional[dict]":
        """Synchronous speech check against the shared STT service's
        ``/detect-speech`` — the blob goes verbatim. Returns its VAD
        report, or None when inconclusive: the gate didn't run
        service-side (off, old service) or the cloud engine will
        decide (Groq has no gate — a cloud-primary config skips the
        check, and a dead service with cloud configured just falls
        through to it). Raises on service failure with no cloud —
        the caller maps that to a client error instead of assuming
        speech."""
        if self.cloud_primary:
            return None
        try:
            return self.transcriber.detect_speech(data, content_type)
        except Exception:
            if self.cloud is not None:
                return None
            raise

    def transcribe_take(
        self,
        data: bytes,
        language: Optional[str] = None,
        content_type: Optional[str] = None,
        prompt: Optional[str] = None,
        trace: Optional[dict] = None,
    ):
        """Route an uploaded take — THE local-vs-cloud decision point.

        Primary is the STT service via ``transcribe_blob`` (blob
        verbatim, service-side decode + VAD gate). ``prompt`` is the
        per-request ``?prompt=`` override. Routing:

        - ``cloud_primary`` (``stt.model: groq``) → Groq only.
        - Service unconfigured/returned nothing (down, transport
          error) → Groq when configured (``stt.fallback: groq``),
          else None.
        - A successful service call — including a gate REJECTION
          ``("", None, report)`` — is returned as-is; the cloud never
          re-judges a gate verdict.
        """
        t = self.transcriber
        if not t.enabled:
            return None
        cloud_prompt = prompt or t.base_prompt or None
        if self.cloud_primary:
            return self._cloud(
                data, content_type, language, cloud_prompt, trace
            )
        result = (
            t.transcribe_blob(
                data, language=language, content_type=content_type,
                prompt_override=prompt, trace=trace,
            )
            if t.service_url
            else None
        )
        if result is not None or self.cloud is None:
            return result
        # Cloud fallback — the service is unconfigured or the call
        # failed (transcribe_blob already logged + traced "error").
        if trace is not None:
            err = trace.pop("error", None)
            trace.clear()
            trace["fallback_from"] = "stt-service"
            trace["primary_error"] = (
                err or "stt.service_url not configured"
            )
        return self._cloud(
            data, content_type, language, cloud_prompt, trace
        )

    def _cloud(
        self,
        data: bytes,
        content_type: Optional[str],
        language: Optional[str],
        prompt: Optional[str],
        trace: Optional[dict],
    ):
        """One Groq call — same ``(text, language, report)`` shape as
        the service path; the report slot is always None (Groq never
        gates)."""
        return self.cloud.transcribe_blob(
            data, content_type=content_type, language=language,
            prompt=prompt, trace=trace,
        )

    def forward_take(
        self,
        data: bytes,
        language: Optional[str],
        client_id: str,
        turn_id: str,
        conversation: Optional[str] = None,
        take=None,
        prompt: Optional[str] = None,
        content_type: Optional[str] = None,
    ) -> None:
        """Background turn from a remote-mic blob, forwarded VERBATIM:
        STT → prompt into the director's conversation queue. The HTTP
        response already left with the ``turn_id``, so a take with no
        transcript is closed as a ``notice {turn_id, reason}`` bus
        event (the requester watches its own turn_ids).
        ``conversation`` pins the transcript to that conversation's
        prompt queue. ``prompt`` is a per-request whisper prompt
        override (``?prompt=``) — it replaces the configured base
        prompt for this take only.

        The STT service's own VAD gate sees the audio — a take it
        rejects (``speech_detected`` false in the report) closes as
        ``no_speech``; an empty transcript is ``no_transcript``.

        ``take`` (a ``take_store.SavedTake``, set while
        ``save_recordings`` is on) gets the STT outcome + trace merged
        into its sidecar once the gate's verdict arrives.

        The trace's engine identity (``stt_client_fields``) rides the
        take's own events as a ``stt`` companion field: ``submit_prompt``
        carries it into the turn's ``speech_assign``/``turn_end`` (the
        ``user_message`` itself is emitted inside the secretary, where
        the trace can't reach), and a dropped take's ``notice`` carries
        it too."""

        def run() -> None:
            trace: dict = {}
            result = self.transcribe_take(
                data, language=language, content_type=content_type,
                prompt=prompt,
                trace=trace,
            )
            transcript, _lang, report = (
                result if result else (None, None, None)
            )
            stt = stt_client_fields(trace) or None
            if take is not None:
                take.finish(result, trace, turn_id=turn_id)
            if report is not None and not report["speech_detected"]:
                logger.info("forwarded take: no speech — dropped")
                self.drop_take(
                    client_id, turn_id, conversation,
                    reason="no_speech", stt=stt,
                )
                return
            if transcript and self.submit_prompt is not None:
                logger.info("forwarded take: %r", transcript)
                self.submit_prompt(
                    transcript, client_id, turn_id, client_id,
                    conversation, stt=stt,
                )
            else:
                logger.info("forwarded take: no transcript — dropped")
                self.drop_take(client_id, turn_id, conversation, stt=stt)

        threading.Thread(target=run, daemon=True).start()

    def drop_take(
        self,
        client_id: str,
        turn_id: str,
        conversation: Optional[str] = None,
        reason: str = "no_transcript",
        stt: Optional[dict] = None,
    ) -> None:
        """Stored notice closing a take that never reaches the agent
        (the VAD gate saw no speech, or STT came back empty) — the
        uploader's turn resolves DROPPED instead of hanging. ``stt``
        is ``stt_client_fields`` — which engine judged/served the
        take, when known."""
        if self.emit is None:
            return
        self.emit(
            "notice",
            turn_id=turn_id,
            source=client_id,
            source_kind="user",
            reason=reason,
            text=DROP_TEXT,
            **({"stt": stt} if stt else {}),
            **({"ref": conversation} if conversation else {}),
        )


__all__ = ["TakeIntake", "DROP_TEXT", "SAMPLE_RATE", "stt_client_fields"]
