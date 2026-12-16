"""Filesystem locations — stdlib only (the installer imports this before
the repo venv exists)."""
from __future__ import annotations

import os
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
BDOCKER_DIR = PKG_DIR.parent
REPO = BDOCKER_DIR.parent.parent

GROUP = "blue-secretary"


def home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def config_dir() -> Path:
    """~/.config/blue-secretary — the same dir bsec and the director read
    (they hardcode ~/.config, not $XDG_CONFIG_HOME)."""
    return home() / ".config" / "blue-secretary"


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(home() / ".local" / "share")
    return Path(base) / "blue-secretary"


def state_dir() -> Path:
    """Per-user bdocker state (fingerprints of the last successful up)."""
    base = os.environ.get("XDG_STATE_HOME") or str(home() / ".local" / "state")
    return Path(base) / "blue-secretary" / "bdocker"


def bin_dir() -> Path:
    return home() / ".local" / "bin"


def docker_project_dir(env: str) -> Path:
    """Where `bsec docker up` renders the env's compose project."""
    return config_dir() / "docker" / env


def env_config_files(env: str) -> tuple[Path, Path]:
    """(<env>.agent_config.yaml, <env>.config.yaml)."""
    d = config_dir()
    return d / f"{env}.agent_config.yaml", d / f"{env}.config.yaml"


def bsec_bin(repo: Path = REPO) -> Path:
    return repo / "scripts" / "bsec"


def host_launcher(repo: Path = REPO) -> Path:
    """The env's host window engine — ``scripts/blauncher`` (the
    run_blue_director.sh port). The frozen bash script remains as the
    fallback on checkouts that predate the port — the same selection
    ``bdirector`` applied."""
    launcher = repo / "scripts" / "blauncher" / "blauncher"
    if os.access(launcher, os.X_OK):
        return launcher
    return repo / "scripts" / "run_blue_director.sh"


def keeper_client(repo: Path = REPO) -> Path:
    return repo / "port-keeper" / "src" / "port_keeper" / "client.py"
