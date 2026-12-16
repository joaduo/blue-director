"""Opus decode for the STT service's compressed ``/stream`` intake.

``WS /stream?codec=opus`` carries one raw Opus packet per binary
WebSocket message (packet boundaries are the socket's own — no
header). ``OpusStreamDecoder.feed`` decodes each packet straight to
f32le 16 kHz mono — libopus emits 16 kHz natively (its output rates
are 8/12/16/24/48 kHz, so no resampler is involved) — and re-frames
it into fixed-size pieces so the shared ``DropOldestQueue`` bound
stays measured in audio time, exactly like the raw path.

opuslib is a pure-python ctypes binding: it needs the system
``libopus`` shared library (macOS ``brew install opus``, Ubuntu
``libopus0`` — installed by ``scripts/setup/setup_linux_dev_env.sh``).
Import failures or a missing library surface at decoder creation,
not at import, so the uncompressed path never pays for a machine
without the codec.
"""

import logging

logger = logging.getLogger(__name__)

#: Decode-side sample rate / channel count — the STT stream contract.
SAMPLE_RATE = 16000
CHANNELS = 1

#: Buffer cap for one decode call, in samples per channel: an Opus
#: packet holds at most 120 ms -> 1920 samples at 16 kHz. Sized for
#: 120 ms at 48 kHz so any packet a client can send fits.
MAX_FRAME_SAMPLES = 5760


class OpusStreamDecoder:
    """One ``/stream`` connection's Opus decoder: packets in, f32le
    frames out.

    ``feed`` never raises: an undecodable packet is counted in
    ``dropped`` and yields nothing — a momentary glitch, like a lost
    frame on the raw path. Decoded PCM is buffered and emitted only
    in full ``frame_bytes`` pieces; a sub-frame tail waits for the
    next packet (at most ~64 ms of held audio).
    """

    def __init__(self, frame_bytes: int) -> None:
        try:
            import opuslib
        except ImportError as e:
            raise RuntimeError("opuslib is not installed") from e
        try:
            self._dec = opuslib.Decoder(SAMPLE_RATE, CHANNELS)
        except Exception as e:
            raise RuntimeError(
                f"libopus unavailable ({e}) — install the system "
                "library (macOS: brew install opus; Ubuntu: libopus0)"
            ) from e
        #: Decoded output is emitted in pieces of exactly this many
        #: bytes (the service's ``STREAM_AUDIO_BLOCK`` in bytes), so
        #: the intake queue bound stays in audio time.
        self._frame_bytes = frame_bytes
        self._buf = bytearray()
        #: Undecodable packets seen this session.
        self.dropped = 0

    def feed(self, packet: bytes) -> "list[bytes]":
        """Decode one Opus packet; returns the complete f32le frames
        it produced (usually 0-1 — a 20 ms packet decodes to 1280 B,
        under one frame)."""
        try:
            pcm = self._dec.decode_float(packet, MAX_FRAME_SAMPLES)
        except Exception:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 100 == 0:
                logger.warning(
                    "stream: opus decode failed (%d packets dropped)",
                    self.dropped,
                )
            return []
        self._buf += pcm
        frames = []
        while len(self._buf) >= self._frame_bytes:
            frames.append(bytes(self._buf[: self._frame_bytes]))
            del self._buf[: self._frame_bytes]
        return frames
