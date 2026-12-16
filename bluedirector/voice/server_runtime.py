"""Voice satellite runtime — the typed component set the server
endpoints operate on, plus the construction/wiring that used to live
inline in the FastAPI lifespan.

``build_runtime`` assembles a :class:`VoiceRuntime` from
``config.yaml``: components, peer tokens, the ``.voice-token`` file,
pipeline/segmenter/bus wiring, button-mode normalization and boot-time
device resolution (a missing device never stops startup — the spec's
name is kept for re-resolution on first use). ``server.py`` mounts the
result as ``api.state.runtime``; ``server_actions.py`` implements the
request policy on top of it.
"""

import logging
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import sounddevice as sd
import typer

from .. import auth as authmod
from .. import keeper
from . import config
from .agent import AgentClient
from .audio import PortAudio, resolve_device
from .bus_client import BusClient, ws_url
from .lang_detect import LanguageDetector
from .latency import Latency
from .pipeline import TurnPipeline
from .recorder import Recorder
from .stt import Transcriber
from .tts import Speaker
from .vad import VadSegmenter

logger = logging.getLogger(__name__)

BUTTON_MODES = {"browser_mic", "mac_mic_browser_tts", "auto"}


def canonical_button_mode(mode: str) -> Optional[str]:
    """Normalize a ``button.mode`` value — ``browser_mic`` is an
    accepted alias of ``auto`` (presence-driven capture). Unknown
    modes return None."""
    if mode == "browser_mic":
        mode = "auto"
    return mode if mode in BUTTON_MODES else None


@dataclass
class DeviceResolution:
    """Boot-time outcome for one device spec: the resolved index and
    the name kept for re-resolution on first use. ``index=None`` means
    the spec could not be resolved — the component re-resolves by
    ``name`` when the device appears (a re-paired BT headset); ``name``
    is None for numeric specs, which can't be re-resolved."""

    index: Optional[int]
    name: Optional[str]


def resolve_device_spec(
    spec, kind: str = "input"
) -> Optional[DeviceResolution]:
    """Resolve one configured device spec (index or name substring).

    ``spec=None`` means unconfigured — returns None. An unresolvable
    spec is not fatal: it logs the fallback and returns
    ``index=None`` + the name to retry by."""
    if spec is None:
        return None
    label = "Input" if kind == "input" else "Output"
    verb = "record" if kind == "input" else "playback"
    try:
        index = resolve_device(spec, kind)
        name = sd.query_devices(index)["name"]
        typer.echo(f"{label} device: [{index}] {name}")
        return DeviceResolution(index, name)
    except Exception as e:
        # Device off (e.g. BT headset not paired yet): start anyway
        # and re-resolve by name on the first recording.
        typer.echo(
            f"{label} device {spec!r} unavailable ({e}); "
            f"will re-resolve on {verb}"
        )
        return DeviceResolution(
            None,
            None if str(spec).lstrip("-").isdigit() else str(spec),
        )


@dataclass
class VoiceRuntime:
    """The satellite's wired component set — one typed owner instead
    of the old ``api.state`` attribute bag.

    ``button_mode``/``button_path``/``last_toggle_at`` are mutable
    request-policy state (``server_actions`` reads and writes them);
    everything else is fixed at construction."""

    pa: PortAudio
    recorder: Recorder
    transcriber: Transcriber
    speaker: Speaker
    agent: AgentClient
    latency: Latency
    pipeline: TurnPipeline
    segmenter: VadSegmenter
    bus_client: BusClient
    button_mode: str = "auto"
    button_path: Optional[str] = None
    last_toggle_at: Optional[datetime] = None

    def warmup(self) -> None:
        """Boot warmup: pre-warm the STT service call, start the
        speaker worker and the VAD consumer."""
        self.transcriber.warmup()
        self.speaker.warmup()
        self.segmenter.start_worker()

    def shutdown(self) -> None:
        """Teardown order: drop the bus link, finish a take still in
        flight, then stop the speaker."""
        self.bus_client.shutdown()
        if self.recorder.recording:
            self.recorder.stop()
        self.speaker.shutdown()


def build_runtime(
    cfg: Optional[dict] = None,
    *,
    own_token: Optional[str] = None,
    peer_token_fn=keeper.peer_token,
    bus_client_factory=BusClient,
) -> VoiceRuntime:
    """Construct and wire the satellite runtime.

    ``cfg`` defaults to ``config.load_config()``; ``own_token`` is the
    app's own Bearer credential (written to ``.voice-token`` for local
    tools); ``peer_token_fn``/``bus_client_factory`` are the test seams
    for the keeper lookup and the bus socket.
    """
    if cfg is None:
        cfg = config.load_config()
    pa = PortAudio()
    recorder = Recorder(pa=pa, recordings_dir=config.recordings_dir(cfg))
    transcriber = Transcriber(cfg.get("stt") or {})
    latency = Latency()
    speaker = Speaker(
        cfg.get("tts") or {}, pa, latency, beeps=cfg.get("beeps")
    )
    agent = AgentClient(cfg.get("agent") or {})
    agent_url_env = os.environ.get(config.AGENT_URL_ENV_VAR)
    if agent_url_env:
        agent.url = agent_url_env.rstrip("/")
    env_name = os.environ.get("BLUEDIRECTOR_ENV", "dev")
    # Peer access tokens, resolved through our PortKeeper identity:
    # the secretary (bus + last-reply REST) and the shared STT
    # service. None when the launcher didn't inject an identity —
    # the peers then run unauthenticated too (dev mode).
    agent_token = peer_token_fn(env_name, "blue-director")
    agent.token = agent_token
    transcriber.service_token = peer_token_fn("shared", "stt-server")
    # The launcher runs the server with cwd = the secretary home
    # (or --home sets BLUEDIRECTOR_HOME) — .voice-token sits next to the
    # secretary's .service-token for the local tools.
    authmod.write_service_token(
        Path(os.environ.get("BLUEDIRECTOR_HOME") or Path.cwd())
        / ".voice-token",
        own_token,
    )
    pipeline = TurnPipeline(
        recorder,
        transcriber,
        speaker,
        agent,
        latency,
        lang_detect=LanguageDetector(
            (cfg.get("tts") or {}).get("language_detection")
        ),
    )
    pipeline.speak_all_messages = bool(
        (cfg.get("agent") or {}).get("speak_all_messages", True)
    )
    pipeline.save_recordings = recorder.save_recordings = bool(
        cfg.get("save_recordings", False)
    )
    segmenter = VadSegmenter(
        cfg.get("stt") or {}, transcriber,
        on_turn_end=pipeline.auto_stop_turn,
    )
    pipeline.segmenter = segmenter
    pa.recorder, pa.speaker = recorder, speaker
    if segmenter.enabled:
        recorder.taps.append(segmenter.tap)

    # The secretary bus is the single event channel: presence,
    # speech assignments and voice.* control events all ride on the
    # outbound WS — the voice server is a bus peer, not a hub.
    bus_client = bus_client_factory(ws_url(agent.url), token=agent_token)
    pipeline.bus_client = bus_client

    raw_mode = (cfg.get("button") or {}).get("mode", "auto")
    button_mode = canonical_button_mode(raw_mode)
    if button_mode is None:
        logger.warning("unknown button.mode %r — using 'auto'", raw_mode)
        button_mode = "auto"

    rt = VoiceRuntime(
        pa=pa,
        recorder=recorder,
        transcriber=transcriber,
        speaker=speaker,
        agent=agent,
        latency=latency,
        pipeline=pipeline,
        segmenter=segmenter,
        bus_client=bus_client,
        button_mode=button_mode,
    )
    resolve_device_specs(rt, cfg)
    return rt


def resolve_device_specs(rt: VoiceRuntime, cfg: dict) -> None:
    """Resolve the configured input/output devices at boot
    (``--device`` env override > ``config.yaml``). A spec that does not
    resolve never stops startup — the name is kept for re-resolution
    on first use."""
    spec = os.environ.get(config.DEVICE_ENV_VAR) or cfg.get("device")
    res = resolve_device_spec(spec, "input")
    if res is not None:
        rt.recorder.device, rt.recorder.device_name = res.index, res.name
    out_spec = (
        os.environ.get(config.OUTPUT_DEVICE_ENV_VAR)
        or cfg.get("output_device")
    )
    res = resolve_device_spec(out_spec, "output")
    if res is not None:
        rt.speaker.output_device = res.index
        rt.speaker.output_device_name = res.name
