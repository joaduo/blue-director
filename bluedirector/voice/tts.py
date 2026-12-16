"""Speaker: macOS `say` TTS rendered to a temp WAV and played through
the configured output device. Playback is serialized on a worker
thread."""

import logging
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Optional

import numpy as np
import sounddevice as sd
import soundfile as sf

from . import config
from .audio import PortAudio, find_device_index
from .latency import Latency

logger = logging.getLogger(__name__)

TARGET_PEAK = 0.89
SAY_WAV_FORMAT = "LEI16@44100"
SAY_SAMPLE_RATE = 44100

# Named confirmation-tone events; the `beeps:` config section merges
# over these per event, per field.
BEEP_DEFAULTS = {
    "start":         {"freq": 880.0, "ms": 90,  "count": 1, "gap_ms": 0,   "vol": 0.25},
    "stop":          {"freq": 660.0, "ms": 90,  "count": 1, "gap_ms": 0,   "vol": 0.25},
    "auto_stop":     {"freq": 880.0, "ms": 70,  "count": 2, "gap_ms": 90,  "vol": 0.25},
    "press":         {"freq": 980.0, "ms": 60,  "count": 1, "gap_ms": 0,   "vol": 0.25},
    "release":       {"freq": 560.0, "ms": 60,  "count": 1, "gap_ms": 0,   "vol": 0.25},
    "no_client":     {"freq": 440.0, "ms": 160, "count": 2, "gap_ms": 120, "vol": 0.35},
    "repeat":        {"freq": 520.0, "ms": 80,  "count": 1, "gap_ms": 0,   "vol": 0.25},
    "stop_speaking": {"freq": 330.0, "ms": 120, "count": 1, "gap_ms": 0,   "vol": 0.25},
    "stt_failed":    {"freq": 240.0, "ms": 160, "count": 2, "gap_ms": 90,  "vol": 0.30},
    "agent_down":    {"freq": 300.0, "ms": 200, "count": 1, "gap_ms": 0,   "vol": 0.30},
    "reload":        {"freq": 700.0, "ms": 50,  "count": 3, "gap_ms": 60,  "vol": 0.20},
}

# field -> (min, max, cast); out-of-range values clamp, non-numeric
# values are dropped with a warning.
BEEP_BOUNDS = {
    "freq": (20.0, 20000.0, float),
    "ms": (1, 2000, int),
    "count": (1, 10, int),
    "gap_ms": (0, 2000, int),
    "vol": (0.0, 1.0, float),
}


def _clamp_beep_field(key: str, value):
    """Cast + clamp one beep spec field; None on a bad value."""
    lo, hi, cast = BEEP_BOUNDS[key]
    try:
        return min(hi, max(lo, cast(value)))
    except (TypeError, ValueError):
        return None


def resolve_beep_specs(cfg: "Optional[dict]") -> dict:
    """Merge a `beeps:` config section over BEEP_DEFAULTS, per event
    and per field; unknown events/keys and bad values warn + skip."""
    specs = {event: dict(spec) for event, spec in BEEP_DEFAULTS.items()}
    for event, fields in (cfg or {}).items():
        if event not in specs or not isinstance(fields, dict):
            logger.warning("unknown beep event %r — ignored", event)
            continue
        for key, val in fields.items():
            if key not in BEEP_BOUNDS:
                logger.warning(
                    "unknown beep field %r.%s — ignored", event, key
                )
                continue
            clamped = _clamp_beep_field(key, val)
            if clamped is None:
                logger.warning(
                    "bad beep value %r.%s=%r — using default",
                    event, key, val,
                )
                continue
            specs[event][key] = clamped
    return specs


def build_beep_buffer(spec: dict, sr: int) -> np.ndarray:
    """`count` sine pulses of `ms` separated by `gap_ms` of silence,
    rendered into a single buffer — atomic in the play queue and
    cleared as a unit by stop(). The 5 ms fade applies per pulse."""
    n_pulse = max(1, int(sr * spec["ms"] / 1000))
    n_gap = max(0, int(sr * spec["gap_ms"] / 1000))
    t = np.arange(n_pulse, dtype=np.float32)
    pulse = spec["vol"] * np.sin(2 * np.pi * spec["freq"] * t / sr)
    ramp = int(0.005 * sr)
    if ramp * 2 < n_pulse:
        pulse[:ramp] *= np.linspace(0.0, 1.0, ramp)
        pulse[-ramp:] *= np.linspace(1.0, 0.0, ramp)
    gap = np.zeros(n_gap, dtype=np.float32)
    parts = [pulse]
    for _ in range(int(spec["count"]) - 1):
        if n_gap:
            parts.append(gap)
        parts.append(pulse)
    return np.concatenate(parts).astype(np.float32)


class Speaker:
    """macOS `say` TTS. Playback is serialized on a worker thread.

    The output stream is lazy: it opens on the first pushed audio and
    is released after STREAM_IDLE_S of silence — an open context pins
    coreaudiod's PreventUserIdleSystemSleep assertion even while it
    plays zeros, which would keep the host awake for as long as the
    server runs."""

    STREAM_RETRY_S = 1.0
    STREAM_IDLE_S = 30.0
    IDLE_CHECK_S = 5.0
    AUDIO_CACHE_MAX = 2

    def __init__(
        self,
        cfg: dict,
        pa: Optional[PortAudio] = None,
        latency: Optional[Latency] = None,
        beeps: Optional[dict] = None,
    ) -> None:
        self.enabled = cfg.get("enabled", True)
        self.language = cfg.get("language") or "es"
        self.echo = cfg.get("echo", True)
        self.say_voice = cfg.get("say_voice")
        self.set_beeps(beeps)
        self.pa = pa if pa is not None else PortAudio()
        self.latency = latency if latency is not None else Latency()
        self.output_device: Optional[int] = None
        self.output_device_name: Optional[str] = None
        self._audio_cache: "OrderedDict[str, Optional[list]]" = (
            OrderedDict()
        )
        self._cancel_playback = threading.Event()
        self._playing = False
        self._queue: "queue.Queue" = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._say_voices: Optional[dict] = None
        self._stream: Optional[sd.OutputStream] = None
        self._stream_sr: Optional[int] = None
        self._stream_retry_at = 0.0
        self._play_lock = threading.Lock()
        self._play_q: "deque[np.ndarray]" = deque()
        self._pending: Optional[np.ndarray] = None
        self._buffered = 0
        # Last moment audio reached the output — push time, re-stamped
        # by the callback the moment the queue runs dry.
        self._last_play_at = 0.0

    def warmup(self) -> None:
        """Start the worker thread — synthesis (`say` subprocess calls)
        and playback queueing all live on it."""
        if not self.enabled:
            return
        if self._worker is None:
            self._worker = threading.Thread(
                target=self._work_loop, daemon=True
            )
            self._worker.start()

    def shutdown(self) -> None:
        self._queue.put(None)
        self._clear_playback()
        if self._worker is not None:
            self._worker.join(timeout=5)
        with self.pa.lock:
            if self._stream is not None:
                try:
                    self._stream.abort()
                    self._stream.close()
                except Exception:
                    logger.exception("output stream close failed")
                self._stream = None

    def speak(
        self,
        text: str,
        language: Optional[str] = None,
        cache_key: Optional[str] = None,
    ) -> bool:
        """Queue an utterance."""
        text = (text or "").strip()
        if not self.enabled or not text:
            return False
        self._queue.put((text, language or self.language, cache_key))
        return True

    def replay(self, cache_key: Optional[str]) -> bool:
        """Push a cached speak() group's synthesized audio straight to
        playback, skipping re-synthesis. Returns False on cache miss
        (or when the group was interrupted mid-synthesis)."""
        parts = self._audio_cache.get(cache_key or "")
        if not parts:
            return False
        self._cancel_playback.clear()
        # list(): an in-flight item may still be extending the entry.
        for audio, sr in list(parts):
            self._push_audio(audio, sr)
        return True

    def set_beeps(self, cfg: Optional[dict]) -> None:
        """(Re)build the beep spec map — init and config reload."""
        self._beep_specs = resolve_beep_specs(cfg)

    def beep(self, event: str = "start", **overrides) -> None:
        """Confirmation tone pattern through the playback stream.

        `event` selects a named spec (`beeps:` config merged over
        BEEP_DEFAULTS); kwargs override spec fields for one shot.
        """
        if not self.enabled or not self._ensure_stream():
            return
        spec = self._beep_specs.get(event)
        if spec is None:
            logger.warning("unknown beep event %r — using 'start'", event)
            spec = self._beep_specs["start"]
        spec = dict(spec)
        for key, val in overrides.items():
            if key in BEEP_BOUNDS:
                clamped = _clamp_beep_field(key, val)
                if clamped is not None:
                    spec[key] = clamped
        self._cancel_playback.clear()
        self._push_audio(
            build_beep_buffer(spec, self._stream_sr), self._stream_sr
        )

    def stop(self) -> None:
        """Drain pending utterances and silence current playback,
        including an utterance still being synthesized."""
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        self._cancel_playback.set()
        self._clear_playback()

    @property
    def speaking(self) -> bool:
        return (
            self._playing
            or not self._queue.empty()
            or self._buffered > 0
        )

    @property
    def queued(self) -> int:
        return self._queue.qsize()

    def _work_loop(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=self.IDLE_CHECK_S)
            except queue.Empty:
                self._release_stream_if_idle()
                continue
            if item is None:
                return
            self._cancel_playback.clear()
            text, lang, cache_key = item
            gain = None
            parts = [] if cache_key else None
            try:
                for part, sr in self._synthesize_parts(text, lang):
                    if self._cancel_playback.is_set():
                        break
                    audio = np.asarray(part, dtype=np.float32)
                    if gain is None:
                        peak = float(np.abs(audio).max()) if audio.size else 0.0
                        gain = TARGET_PEAK / peak if peak > 1e-4 else 1.0
                    audio = audio * gain
                    if parts is not None:
                        parts.append((audio, sr))
                    if self.latency.mark_once("tts_first_audio"):
                        self.latency.report()
                    self._push_audio(audio, sr)
            except Exception:
                logger.exception("TTS failed for %r", text[:60])
            if cache_key:
                self._cache_audio(cache_key, parts)

    def _cache_audio(
        self, cache_key: str, parts: "Optional[list]"
    ) -> None:
        # Items sharing a cache_key (e.g. sentence chunks of one agent
        # reply) accumulate into a single entry. None marks a group
        # interrupted mid-synthesis: replay() misses on it and callers
        # fall back to re-synthesizing the full text.
        if self._cancel_playback.is_set():
            self._audio_cache[cache_key] = None
        elif self._audio_cache.get(cache_key) is not None:
            self._audio_cache[cache_key].extend(parts)
        elif cache_key not in self._audio_cache:
            self._audio_cache[cache_key] = parts
        self._audio_cache.move_to_end(cache_key)
        while len(self._audio_cache) > self.AUDIO_CACHE_MAX:
            self._audio_cache.popitem(last=False)

    def _synthesize_parts(self, text: str, lang: str):
        """Yield (audio, sample_rate) chunks — `say` renders the whole
        utterance in one shot."""
        yield self._synthesize_say(text, lang)

    # -- output stream (lazy open, idle release) ------------------------

    def _open_stream(self) -> None:
        sr = SAY_SAMPLE_RATE
        self._stream_sr = sr
        stream = sd.OutputStream(
            samplerate=sr,
            channels=config.CHANNELS,
            device=self.output_device,
            dtype="float32",
            callback=self._audio_callback,
        )
        try:
            stream.start()
        except Exception:
            stream.close()
            raise
        self._stream = stream

    def _close_stream(self) -> None:
        """Close the playback stream if open; drops queued playback."""
        with self.pa.lock:
            if self._stream is None:
                return
            try:
                self._stream.close()
            except Exception:
                logger.exception("output stream close failed")
            self._stream = None
            self._clear_playback()

    def _release_stream_if_idle(self) -> None:
        """Close the output stream after STREAM_IDLE_S of silence.

        Called from the worker's queue.get() timeout. The `speaking`
        check runs under pa.lock so a _push_audio in flight (which
        holds the lock across ensure+append) is seen either before the
        close or reopens the stream right after it.
        """
        with self.pa.lock:
            if (
                self._stream is None
                or self.speaking
                or time.monotonic() - self._last_play_at
                    < self.STREAM_IDLE_S
            ):
                return
            logger.info(
                "releasing idle output stream (%.0fs silent)",
                self.STREAM_IDLE_S,
            )
            self._close_stream()

    def _ensure_stream(self) -> bool:
        """(Re)open the playback stream when missing or dead.

        A removed device kills the PortAudio stream for good — it does
        not recover on its own — so reopen lazily on the next playback,
        with a short backoff while the device stays unavailable. If a
        reopen fails on a stale AudioObjectID, a PortAudio re-init
        refreshes the device list before one more try.
        """
        if self._stream is not None and self._stream.active:
            return True
        with self.pa.lock:
            if self._stream is not None and self._stream.active:
                return True
            if time.monotonic() < self._stream_retry_at:
                return False
            self._close_stream()
            self._re_resolve_output()
            try:
                self._open_stream()
            except Exception as e:
                logger.warning("output stream open failed: %s", e)
                self._stream = None
                if self.pa.reinit():
                    self._re_resolve_output()
                    try:
                        self._open_stream()
                    except Exception as e2:
                        logger.warning(
                            "output open failed after re-init: %s", e2
                        )
                        self._stream = None
                if self._stream is None:
                    self._stream_retry_at = (
                        time.monotonic() + self.STREAM_RETRY_S
                    )
                    return False
            return True

    def _re_resolve_output(self) -> None:
        """Rebind `self.output_device` to the configured output's
        current index, or None (default output) when it is absent."""
        if not self.output_device_name:
            return
        try:
            idx = find_device_index(self.output_device_name, "output")
        except Exception:
            logger.exception("output device re-resolution failed")
            return
        if idx is None:
            if self.output_device is not None:
                logger.warning(
                    "output device %r unavailable; "
                    "falling back to default output",
                    self.output_device_name,
                )
        elif idx != self.output_device:
            logger.info(
                "output device %r re-resolved: %s -> [%d]",
                self.output_device_name, self.output_device, idx,
            )
        self.output_device = idx

    def _push_audio(self, audio: np.ndarray, sr: int) -> None:
        if self._cancel_playback.is_set():
            return
        # pa.lock covers ensure+append so the idle release can't close
        # the stream in between and strand this chunk.
        with self.pa.lock:
            if not self._ensure_stream():
                return
            if sr != self._stream_sr:
                audio = self._resample(audio, sr)
            with self._play_lock:
                self._playing = True
                self._play_q.append(audio)
                self._buffered += audio.size
            self._last_play_at = time.monotonic()

    def _clear_playback(self) -> None:
        with self._play_lock:
            self._play_q.clear()
            self._pending = None
            self._buffered = 0
        self._playing = False

    def _audio_callback(self, outdata, frames, _time, status) -> None:
        if status:
            logger.debug("output stream status: %s", status)
        out = outdata[:, 0]
        filled = 0
        with self._play_lock:
            while filled < frames and (
                self._pending is not None or self._play_q
            ):
                if self._pending is None:
                    self._pending = self._play_q.popleft()
                take = min(frames - filled, self._pending.size)
                out[filled:filled + take] = self._pending[:take]
                self._pending = self._pending[take:]
                self._buffered -= take
                filled += take
                if not self._pending.size:
                    self._pending = None
            if self._pending is None and not self._play_q:
                if self._playing:
                    self._playing = False
                    self._last_play_at = time.monotonic()
        if filled < frames:
            out[filled:] = 0.0

    def _resample(self, audio: np.ndarray, sr: int) -> np.ndarray:
        """Resample to the stream rate (defensive — `say` audio and
        the stream both run at SAY_SAMPLE_RATE)."""
        try:
            from math import gcd

            from scipy.signal import resample_poly

            g = gcd(sr, self._stream_sr)
            return resample_poly(
                audio, self._stream_sr // g, sr // g
            ).astype(np.float32)
        except ImportError:
            n = int(round(audio.size * self._stream_sr / sr))
            x_old = np.linspace(0.0, 1.0, audio.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, n, endpoint=False)
            return np.interp(x_new, x_old, audio).astype(np.float32)

    def _say_voice_for(self, lang: str) -> Optional[str]:
        """First installed `say` voice matching the language prefix."""
        if self._say_voices is None:
            self._say_voices = {}
            try:
                out = subprocess.run(
                    ["say", "-v", "?"], capture_output=True, text=True
                ).stdout
                for line in out.splitlines():
                    m = re.match(r"(.+?)\s{2,}([a-z]{2})_[A-Za-z]{2}", line)
                    if m:
                        self._say_voices.setdefault(
                            m.group(2), m.group(1).strip()
                        )
            except Exception:
                pass
        return self._say_voices.get((lang or "")[:2])

    def _synthesize_say(
        self, text: str, lang: str
    ) -> "tuple[np.ndarray, int]":
        if sys.platform != "darwin":
            raise RuntimeError("`say` TTS is macOS-only")
        with tempfile.NamedTemporaryFile(
            suffix=".wav", delete=False
        ) as tmp:
            tmp_path = Path(tmp.name)
        try:
            cmd = [
                "say", "-o", str(tmp_path),
                f"--data-format={SAY_WAV_FORMAT}", text,
            ]
            voice = self.say_voice or self._say_voice_for(lang)
            if voice:
                cmd += ["-v", voice]
            subprocess.run(cmd, check=True, capture_output=True)
            audio, sr = sf.read(tmp_path, dtype="float32")
            return audio, sr
        finally:
            tmp_path.unlink(missing_ok=True)
