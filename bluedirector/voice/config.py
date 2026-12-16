"""Voice-server paths, shared constants and config.yaml I/O."""

import os
from pathlib import Path
from typing import Optional

import yaml

from ..config import _load_yaml, config_path, home_dir

SAMPLE_RATE = 16000
CHANNELS = 1

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEVICE_ENV_VAR = "BLUEBUTTON_DEVICE"
OUTPUT_DEVICE_ENV_VAR = "BLUEBUTTON_OUTPUT_DEVICE"
AGENT_URL_ENV_VAR = "BLUEBUTTON_AGENT_URL"
RECORDINGS_DIR_ENV_VAR = "BLUEBUTTON_RECORDINGS_DIR"
STT_URL_ENV_VAR = "BLUEBUTTON_STT_URL"
VAD_FILTER_ENV_VAR = "BLUEBUTTON_VAD_FILTER"


def config_file() -> Path:
    return config_path()


def default_recordings_dir() -> Path:
    return home_dir() / "recordings"


def recordings_dir(cfg: dict) -> Path:
    """BLUEBUTTON_RECORDINGS_DIR env > config.yaml `recordings_dir` >
    <home>/recordings. Relative paths resolve against the home dir."""
    spec = os.environ.get(RECORDINGS_DIR_ENV_VAR) or cfg.get(
        "recordings_dir"
    )
    if not spec:
        return default_recordings_dir()
    p = Path(str(spec)).expanduser()
    return p if p.is_absolute() else home_dir() / p


def load_config() -> dict:
    """config.yaml only — never the merged bluedirector view: save_config
    writes this dict back and must not leak agent_config.yaml keys."""
    return _load_yaml(config_file())


def save_config(cfg: dict) -> None:
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(cfg, sort_keys=False))


def resolve_audio(spec) -> Optional[Path]:
    """Resolve an audio path (wav/mp3/flac/ogg) relative to the home
    dir; None if missing."""
    p = Path(str(spec))
    if not p.is_absolute():
        p = home_dir() / p
    return p if p.exists() else None
