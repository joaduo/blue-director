"""TurnPipeline: post-stop turn flow — transcript -> .txt -> prompt
over the secretary bus -> sentence chunks -> speaker (when the
secretary assigns the turn to the voice server)."""

import logging
import threading
import uuid
from pathlib import Path
from typing import Optional

from .agent import AgentClient, SentenceChunker
from .lang_detect import UND, LanguageDetector
from .latency import Latency
from .recorder import NotRecording, Recorder
from .stt import Transcriber
from .tts import Speaker

logger = logging.getLogger(__name__)


class TurnPipeline:
    """Owns the per-turn glue: agent-stream cancellation and the last
    agent reply, plus the shared post-stop processing. `segmenter` is
    attached after construction (the segmenter itself is built with
    `on_turn_end=auto_stop_turn`, so the wiring is circular)."""

    def __init__(
        self,
        recorder: Recorder,
        transcriber: Transcriber,
        speaker: Speaker,
        agent: AgentClient,
        latency: Latency,
        lang_detect: Optional[LanguageDetector] = None,
    ) -> None:
        self.recorder = recorder
        self.transcriber = transcriber
        self.speaker = speaker
        self.agent = agent
        self.latency = latency
        # Local detector for texts that arrive without the
        # secretary-stamped `lang` (a fetched last reply); turns
        # prefer the bus events' `lang` when one lands.
        self.lang_detect = (
            lang_detect if lang_detect is not None else LanguageDetector()
        )
        # Hot-reloadable flags (lifespan + /button reload_config):
        # speak_all_messages=True (default) speaks every message as
        # its None boundary lands — False speaks only a turn's LAST
        # message; save_recordings=False (default) keeps no take
        # wav/.txt once the turn ends.
        self.speak_all_messages = True
        self.save_recordings = False
        self.segmenter = None  # set in lifespan after VadSegmenter
        # Set in lifespan: the secretary bus client — the pipeline
        # renders locally (`say`) only for turns the secretary assigns
        # to "voice-server"; everything else stays quiet (the assigned
        # web renderer speaks from bus deltas).
        self.bus_client = None
        self._agent_cancel = threading.Event()
        self._reply_seq = 0
        self._last_agent_reply: (
            "Optional[tuple[str, Optional[str], str]]"
        ) = None

    @property
    def last_agent_reply(self):
        return self._last_agent_reply

    def fetch_last_reply(self):
        """Pull the last agent reply from bluedirector (e.g. after a
        voice-server restart) and store it as the current one."""
        if not self.agent.enabled:
            return None
        text = self.agent.last_reply()
        if text:
            lang = self.lang_detect.detect(text)
            self._reply_seq += 1
            self._last_agent_reply = (
                text,
                lang if lang and lang != UND else self.speaker.language,
                f"reply-{self._reply_seq}",
            )
        return self._last_agent_reply

    def cancel_agent(self) -> None:
        """Drop any in-flight LLM->TTS stream (e.g. /speak/stop)."""
        self._agent_cancel.set()

    def _discard_take(self, path: Path) -> None:
        """Delete a transient take wav (+ transcript sidecar) —
        ``save_recordings`` off keeps nothing once the turn closes."""
        if self.save_recordings:
            return
        for p in (path, path.with_suffix(".txt")):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                logger.exception("take cleanup failed: %s", p)

    def transcribe_and_speak(
        self, path: Path
    ) -> "tuple[Optional[str], Optional[str]]":
        """Shared post-stop flow: transcript -> .txt -> agent or echo.

        With ``save_recordings`` off the wav is transient — deleted
        once the turn no longer needs it (the agent reply stream owns
        cleanup)."""
        if self.segmenter is not None and self.segmenter.enabled:
            transcript, language = self.segmenter.finish(path)
        else:
            result = self.transcriber.transcribe(path)
            transcript, language = (
                result[:2] if result else (None, None)
            )
        self.latency.mark("stt_done")
        keep = self.save_recordings
        if transcript is not None:
            logger.info("turn transcript: %r", transcript)
            if keep:
                path.with_suffix(".txt").write_text(transcript + "\n")
            if self.agent.enabled:
                # The bus turn handler owns the take's cleanup — the
                # turn closes when turn_end lands.
                self.stream_agent_reply(transcript, language, path)
            else:
                if self.speaker.echo:
                    self.speaker.speak(transcript, language)
                if not keep:
                    self._discard_take(path)
        else:
            self.speaker.beep("stt_failed")
            self._discard_take(path)
        return transcript, language

    def stream_agent_reply(
        self,
        transcript: str,
        language: Optional[str],
        take_path: Optional[Path] = None,
    ) -> None:
        """Submit the turn over the secretary bus (fire and forget) and
        render it locally only while the secretary assigns it to us —
        deltas arrive as bus events like every other renderer's.

        ``take_path`` is the turn's wav — deleted when the turn ends
        while ``save_recordings`` is off."""
        self._agent_cancel.set()  # kill a previous turn's rendering
        self._agent_cancel = threading.Event()
        cancel = self._agent_cancel
        self._reply_seq += 1
        cache_key = f"reply-{self._reply_seq}"
        turn_id = uuid.uuid4().hex[:8]

        bc = self.bus_client
        if bc is None:
            self.speaker.beep("agent_down")
            if take_path is not None:
                self._discard_take(take_path)
            return

        chunker = SentenceChunker()
        last_only = not self.speak_all_messages
        # speak_all_messages off: emitted chunks buffer per message
        # and only the last one's share is spoken at turn end.
        held: "list[str]" = []
        # "quiet": the turn produced a quiet message (`quiet: true`,
        # the agent's __QUIET__/__WAIT_ON__) — a deliberately silent
        # answer, not a dead agent.
        st = {
            "spoke": False,
            "boundary": False,
            "last_msg": None,
            "quiet": False,
            # Last `lang` a reply event carried — the secretary's
            # detection of the finished message; chunks already spoken
            # keep the transcript's STT language.
            "lang": None,
        }

        def speak(chunk: str) -> None:
            logger.info("tts chunk: %r", chunk)
            if bc.speaker_for(turn_id) == "voice-server":
                self.speaker.speak(
                    chunk, st["lang"] or language, cache_key=cache_key
                )
                st["spoke"] = True

        def emit(chunk: str) -> None:
            if last_only:
                held.append(chunk)
            else:
                speak(chunk)

        def on_event(ev: dict) -> None:
            t = ev.get("type")
            if t == "turn_end":
                # Always runs — cleanup even when this turn was
                # superseded or cancelled.
                if not cancel.is_set():
                    for chunk in chunker.flush():
                        emit(chunk)
                    for chunk in held:
                        speak(chunk)
                self.latency.mark("llm_done")
                # Skip storing when a newer turn already superseded
                # this one.
                if st["last_msg"] and cancel is self._agent_cancel:
                    self._last_agent_reply = (
                        st["last_msg"],
                        st["lang"] or language,
                        cache_key,
                    )
                if take_path is not None:
                    self._discard_take(take_path)
                if (
                    not st["spoke"]
                    and not st["quiet"]
                    and not cancel.is_set()
                    and not ev.get("interrupted")
                    and bc.speaker_for(turn_id) == "voice-server"
                ):
                    self.speaker.beep("agent_down")
                return
            if cancel.is_set():
                return
            # "und" (lingua unsure) keeps the transcript's STT
            # language — better than `say`'s system-default voice.
            if ev.get("lang") and ev["lang"] != UND:
                st["lang"] = str(ev["lang"])
            if t == "agent_chunk":
                if st["boundary"]:
                    # A newer message supersedes the held chunks and
                    # the stored reply — happens on the next message's
                    # first delta, not at the boundary.
                    st["boundary"] = False
                    held.clear()
                self.latency.mark_once("llm_first_token")
                for chunk in chunker.feed(str(ev.get("text") or "")):
                    emit(chunk)
            elif t == "agent_message" and ev.get("quiet"):
                # Text-only message: never spoken, never the reply
                # "repeat" replays.
                st["quiet"] = True
            elif t == "agent_message":
                # Message boundary: end the current utterance so
                # consecutive messages are spoken separately; the
                # echo's text is the authoritative candidate for
                # last_agent_reply.
                for chunk in chunker.flush():
                    emit(chunk)
                st["boundary"] = True
                if ev.get("text"):
                    st["last_msg"] = str(ev["text"])

        # Register before submitting — the reply's events must not
        # arrive to nobody.
        off = bc.on_turn(turn_id, on_event)
        if not bc.submit_prompt(transcript, turn_id):
            off()
            self.speaker.beep("agent_down")
            if take_path is not None:
                self._discard_take(take_path)

    def auto_stop_turn(self) -> None:
        """VAD end-of-turn: stop and process on a side thread (calling
        recorder.stop() from the VAD thread itself would deadlock — the
        VAD loop must keep draining to produce the tail transcript)."""

        def run() -> None:
            try:
                path = self.recorder.stop()
            except NotRecording:
                return
            logger.info(
                "recording AUTO-STOPPED (vad silence) -> %s", path
            )
            if self.bus_client is not None:
                self.bus_client.emit(
                    "voice.recording_state", recording=False
                )
            self.latency.clear()
            self.latency.mark("turn_end")
            self.speaker.beep("auto_stop")
            self.transcribe_and_speak(path)

        threading.Thread(target=run, daemon=True).start()
