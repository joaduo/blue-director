"""Recorder: PortAudio input stream -> take WAV writer + tap queues.

A **take** (``start()``/``stop()``) opens the input stream and feeds
the WAV writer plus the per-take ``taps`` queues (the VAD
segmenter). Every fed queue gets a ``None`` sentinel when the take
ends.
"""

import logging
import queue
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import sounddevice as sd
import soundfile as sf

from . import config
from .audio import PortAudio, find_device_index

logger = logging.getLogger(__name__)


class AlreadyRecording(RuntimeError):
    pass


class NotRecording(RuntimeError):
    pass


class Recorder:
    OPEN_ATTEMPTS = 6
    OPEN_RETRY_S = 0.5
    PA_REINIT_AT = 3  # failed attempt that triggers a PortAudio re-init

    def __init__(
        self,
        device: Optional[int] = None,
        pa: Optional[PortAudio] = None,
        recordings_dir: Optional[Path] = None,
    ) -> None:
        self.device = device
        self.pa = pa if pa is not None else PortAudio()
        self.recordings_dir = recordings_dir
        # False (default) = takes are transient: written to a
        # per-process temp dir and deleted by the pipeline once the
        # turn closes. config.yaml's `save_recordings` opts back in.
        self.save_recordings = False
        self._temp_dir: Optional[Path] = None
        self.device_name: Optional[str] = None
        self._lock = threading.Lock()
        self._stream: Optional[sd.InputStream] = None
        self._queue: Optional[queue.Queue] = None
        self._writer: Optional[threading.Thread] = None
        self.taps: "list[queue.Queue]" = []
        self._sinks: "list[queue.Queue]" = []
        self.file: Optional[Path] = None
        self.started_at: Optional[datetime] = None

    @property
    def recording(self) -> bool:
        """A take is in progress — the WAV writer is live."""
        return self._writer is not None

    @property
    def streaming(self) -> bool:
        """The input stream is open."""
        return self._stream is not None

    @staticmethod
    def _write_loop(path: Path, q: "queue.Queue") -> None:
        with sf.SoundFile(
            path, mode="w", samplerate=config.SAMPLE_RATE,
            channels=config.CHANNELS, subtype="PCM_16",
        ) as f:
            while (block := q.get()) is not None:
                f.write(block)

    def _ensure_stream(self) -> None:
        """Open the input stream unless already open. Caller holds
        ``_lock`` and has already populated ``_sinks``."""
        if self._stream is not None:
            return

        def _tap(data, *_):
            # Reads the live sink list: take sinks join/leave with
            # takes while the stream runs.
            for s in self._sinks:
                s.put(data.copy())

        self._stream = self._open_input(_tap)

    def _close_stream(self) -> None:
        """Stop the input stream; every sink still fed gets ``None``.
        Caller holds ``_lock``."""
        stream = self._stream
        if stream is None:
            return
        with self.pa.lock:
            # flag + close under pa.lock: a re-init either sees the
            # stream and skips, or finds it fully closed
            self._stream = None
            try:
                stream.stop()
                stream.close()
            except Exception:
                logger.exception("input stream close failed")
        for s in self._sinks:
            s.put(None)
        self._sinks = []

    def start(self) -> Path:
        """Begin a take: WAV writer + the per-take taps join the fed
        sinks, and the input stream opens."""
        with self._lock:
            if self.recording:
                raise AlreadyRecording
            if self.save_recordings:
                out_dir = (
                    self.recordings_dir
                    or config.default_recordings_dir()
                )
            else:
                if self._temp_dir is None:
                    self._temp_dir = Path(
                        tempfile.mkdtemp(prefix="bluebutton-takes-")
                    )
                out_dir = self._temp_dir
            out_dir.mkdir(parents=True, exist_ok=True)
            self.file = (
                out_dir / f"{datetime.now():%Y%m%d-%H%M%S}.wav"
            )
            self._queue = queue.Queue()
            self._writer = threading.Thread(
                target=self._write_loop, args=(self.file, self._queue),
                daemon=True,
            )
            self._writer.start()
            take_sinks = [self._queue, *self.taps]
            self._sinks.extend(take_sinks)
            try:
                self._ensure_stream()
            except Exception:
                for s in take_sinks:
                    if s in self._sinks:
                        self._sinks.remove(s)
                    s.put(None)
                self._writer.join()
                self._queue = self._writer = None
                self.file = None
                raise
            self.started_at = datetime.now()
            return self.file

    def _open_input(self, callback) -> sd.InputStream:
        """Open the input stream, tolerating BT device churn.

        A re-paired device comes back under a different index and can
        refuse streams for a moment while it settles: re-resolve by
        name on every attempt and retry; while it is absent, record on
        the default input instead of failing the turn. Persisting
        failures mean PortAudio's device objects are stale (a BT
        re-pair creates new AudioObjectIDs) — a re-init at
        PA_REINIT_AT refreshes the device list.
        """
        err: Optional[Exception] = None
        for attempt in range(1, self.OPEN_ATTEMPTS + 1):
            self._re_resolve_device()
            try:
                with self.pa.lock:
                    stream = sd.InputStream(
                        samplerate=config.SAMPLE_RATE,
                        channels=config.CHANNELS,
                        device=self.device, dtype="int16",
                        callback=callback,
                    )
                    try:
                        stream.start()
                    except Exception:
                        stream.close()
                        raise
                    # under pa.lock so a re-init can't race the
                    # not-yet-published stream
                    self._stream = stream
                return self._stream
            except sd.PortAudioError as e:
                err = e
                if attempt == self.PA_REINIT_AT:
                    logger.warning(
                        "input open failing (%d attempts); "
                        "re-initializing PortAudio",
                        attempt,
                    )
                    self.pa.reinit()
                elif attempt < self.OPEN_ATTEMPTS:
                    logger.warning(
                        "input open failed (attempt %d/%d), retrying: %s",
                        attempt, self.OPEN_ATTEMPTS, e,
                    )
                    time.sleep(self.OPEN_RETRY_S)
        raise err

    def _re_resolve_device(self) -> None:
        """Rebind `self.device` to the configured input's current
        index, or None (default input) when it is absent."""
        if not self.device_name:
            return
        try:
            idx = find_device_index(self.device_name, "input")
        except Exception:
            logger.exception("input device re-resolution failed")
            return
        if idx is None:
            if self.device is not None:
                logger.warning(
                    "input device %r unavailable; "
                    "falling back to default input",
                    self.device_name,
                )
        elif idx != self.device:
            logger.info(
                "input device %r re-resolved: %s -> [%d]",
                self.device_name, self.device, idx,
            )
        self.device = idx

    def stop(self) -> Path:
        """End the take: the writer and per-take taps get their
        ``None`` sentinel and the input stream closes."""
        with self._lock:
            if not self.recording:
                raise NotRecording
            writer, wq, path = self._writer, self._queue, self.file
            self._queue = self._writer = None
            self.started_at = None
            for s in (wq, *self.taps):
                if s in self._sinks:
                    self._sinks.remove(s)
                s.put(None)
            self._close_stream()
            writer.join()
            return path
