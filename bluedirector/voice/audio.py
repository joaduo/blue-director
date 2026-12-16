"""PortAudio coordination and device helpers.

`PortAudio` owns the single RLock that serializes every PortAudio
state change — stream open/close and re-init — so nothing opens a
stream while Pa_Terminate runs. It also performs the terminate/init
re-init that refreshes the stale device list after BT re-pairing.
"""

import logging
import threading
import time
from typing import Optional

import sounddevice as sd
import typer

logger = logging.getLogger(__name__)

PA_REINIT_MIN_S = 10.0


class PortAudio:
    """Shared PortAudio lock + device-list re-init.

    `recorder`/`speaker` are wired in the server lifespan after both
    objects exist; reinit() reads them to skip while recording and to
    close the playback stream before Pa_Terminate.
    """

    def __init__(self) -> None:
        # Serializes every PortAudio state change — stream open/close
        # and re-init — so nothing opens a stream while Pa_Terminate
        # runs. RLock: Speaker._ensure_stream re-enters it via reinit.
        self.lock = threading.RLock()
        self.recorder = None
        self.speaker = None
        self._last_reinit = 0.0

    def reinit(self) -> bool:
        """Refresh PortAudio's device list after BT re-pairing.

        A reconnected BT device comes back with new AudioObjectIDs and
        this PortAudio build has no Pa_UpdateDeviceList, so a full
        Pa_Terminate + Pa_Initialize is the only way to drop the stale
        object references that make Pa_OpenStream fail with 'bad
        object' errors. Requires no open streams: skipped while the
        input stream is open (a take or stream listeners like the
        HUD); the speaker's stream is closed here (it reopens lazily
        on the next playback attempt).
        """
        with self.lock:
            if self.recorder is not None and self.recorder.streaming:
                logger.info(
                    "PortAudio re-init skipped: input stream open"
                )
                return False
            if time.monotonic() - self._last_reinit < PA_REINIT_MIN_S:
                return False
            self._last_reinit = time.monotonic()
            if self.speaker is not None:
                self.speaker._close_stream()
            try:
                while sd._initialized:
                    sd._terminate()
                sd._initialize()
            except Exception:
                logger.exception("PortAudio re-init failed")
                try:
                    sd._initialize()  # best effort: leave PA usable
                except Exception:
                    logger.exception(
                        "PortAudio re-init recovery failed"
                    )
                return False
            logger.warning(
                "PortAudio re-initialized: device list refreshed"
            )
            return True


def resolve_device(spec, kind: str = "input") -> Optional[int]:
    """Return a sounddevice index for an index-or-name spec, or None."""
    if spec in (None, ""):
        return None
    cap = (
        "max_input_channels" if kind == "input"
        else "max_output_channels"
    )
    if isinstance(spec, int) or str(spec).lstrip("-").isdigit():
        idx = int(spec)
        sd.query_devices(idx)  # raises if out of range
        return idx
    matches = [
        i for i, d in enumerate(sd.query_devices())
        if d[cap] > 0 and str(spec).lower() in d["name"].lower()
    ]
    if not matches:
        raise typer.BadParameter(f"no {kind} device matching {spec!r}")
    return matches[0]


def find_device_index(name: str, kind: str) -> Optional[int]:
    """Current index of the device matching `name`, or None."""
    cap = (
        "max_input_channels" if kind == "input"
        else "max_output_channels"
    )
    want = name.lower()
    for i, d in enumerate(sd.query_devices()):
        dev = d["name"].lower()
        if d[cap] > 0 and (want in dev or dev in want):
            return i
    return None


def mlx_device_label() -> str:
    """'gpu (Apple M3 Pro)' / 'cpu' / 'unknown' — where the shared STT
    service's whisper model runs."""
    try:
        import mlx.core as mx

        if mx.default_device().type != mx.DeviceType.gpu:
            return "cpu"
        name = mx.device_info().get("device_name")
        return f"gpu ({name})" if name else "gpu"
    except Exception:
        return "unknown"
