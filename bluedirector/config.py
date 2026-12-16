"""Shared config loading (config.yaml + agent_config.yaml).

Configs live in ``~/.config/blue-secretary/`` — ``config.yaml`` +
``agent_config.yaml``, or their ``<env>.``-prefixed variants when an
env is selected (``--env`` flag or ``BLUEDIRECTOR_ENV``; the prefixed
files must then exist — strict, no fallback).

The secretary home stays the process cwd and state dir (recordings,
.storage, persona): ``BLUEDIRECTOR_HOME`` (or ``--home``) overrides it.
"""

import logging
import os
import threading
from pathlib import Path
from typing import Callable, Optional

import yaml

logger = logging.getLogger(__name__)

HOME_ENV_VAR = "BLUEDIRECTOR_HOME"
ENV_ENV_VAR = "BLUEDIRECTOR_ENV"


def home_dir() -> Path:
    """Resolved lazily so ``--home`` (env set at boot) applies to
    calls made after the flag is processed."""
    spec = os.environ.get(HOME_ENV_VAR)
    if spec:
        return Path(spec).expanduser().resolve()
    return Path.cwd().resolve()


def env_name() -> str:
    return os.environ.get(ENV_ENV_VAR, "").strip()


def config_dir() -> Path:
    return Path.home() / ".config" / "blue-secretary"


def _env_file(name: str) -> Path:
    env = env_name()
    return config_dir() / (f"{env}.{name}" if env else name)


def config_path() -> Path:
    return _env_file("config.yaml")


def agent_config_path() -> Path:
    return _env_file("agent_config.yaml")


def _load_yaml(path: Path) -> dict:
    if path.exists():
        return yaml.safe_load(path.read_text()) or {}
    if env_name():
        raise FileNotFoundError(
            f"{path} — env '{env_name()}' requires the "
            "<env>.-prefixed file to exist"
        )
    return {}


def _merge(base: dict, override: dict) -> dict:
    """Deep-merge override into base (dicts merge, everything else wins)."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config() -> dict:
    return _merge(_load_yaml(config_path()), _load_yaml(agent_config_path()))


def _sig(path: Path):
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


class ConfigWatcher:
    """Poll config files' mtime/size; fire ``on_change(cfg)`` on a good
    save. Last-good wins on YAML errors — a half-written save never
    kills the thread or corrupts the running app.

    ``on_change(cfg) -> dict`` returns the applied result (its
    ``changed`` list rides the ``config_reloaded`` bus event).
    """

    def __init__(
        self,
        on_change: Callable[[dict], dict],
        bus=None,
        poll_s: float = 1.0,
        paths: Optional[list] = None,
        loader: Callable[[], dict] = load_config,
    ) -> None:
        self._on_change = on_change
        self._bus = bus
        self._poll_s = float(poll_s)
        self._loader = loader
        self._paths = (
            [Path(p) for p in paths]
            if paths is not None
            else [config_path(), agent_config_path()]
        )
        self._sigs: dict = {}
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self, cfg: Optional[dict] = None) -> None:
        """Begin polling; ``poll_s <= 0`` disables the watcher.
        ``cfg`` is accepted for call-site compatibility (the watch set
        is the config files alone)."""
        if self._poll_s <= 0 or self._thread is not None:
            return
        self._snapshot()
        self._thread = threading.Thread(
            target=self._loop, name="config-watcher", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def _snapshot(self) -> None:
        self._sigs = {p: _sig(p) for p in self._paths}

    def _loop(self) -> None:
        while not self._stop.wait(self._poll_s):
            try:
                self._poll()
            except Exception:
                logger.exception("config watcher tick failed")

    def _poll(self) -> None:
        changed = False
        for p in self._paths:
            sig = _sig(p)
            if sig != self._sigs.get(p):
                self._sigs[p] = sig
                changed = True
        if not changed:
            return
        try:
            cfg = self._loader()
        except yaml.YAMLError as e:
            logger.warning("config reload skipped — YAML error: %s", e)
            if self._bus is not None:
                self._bus.emit("config_error", error=str(e))
            return
        result = self._on_change(cfg) or {}
        self._snapshot()
        if self._bus is not None:
            self._bus.emit(
                "config_reloaded", changed=result.get("changed") or []
            )
