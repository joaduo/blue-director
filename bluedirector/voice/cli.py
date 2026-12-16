"""Typer app for the voice server; mounted as `voice` in bluedirector.cli."""

import os
import urllib.request
from typing import Optional

import typer
import uvicorn

from ..config import ENV_ENV_VAR
from ..log_setup import service_log_config
from .config import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEVICE_ENV_VAR,
    OUTPUT_DEVICE_ENV_VAR,
    load_config,
    save_config,
)
from .stt_app import STT_IDLE_ENV_VAR, STT_MODEL_ENV_VAR

DEFAULT_STT_PORT = 8773

def __getattr__(name):
    # Lazy PortAudio/device imports: `bluedirector serve` must stay
    # importable on headless Linux hosts where sounddevice cannot
    # initialize a PortAudio backend at module load.
    if name == "sd":
        import sounddevice
        return sounddevice
    if name == "resolve_device":
        from .audio import resolve_device
        return resolve_device
    raise AttributeError(name)


app = typer.Typer(help="Local voice-command recording server.")

ENV_OPTION = typer.Option(
    None,
    "--env",
    help="Env name — selects <env>.config.yaml in "
    "~/.config/blue-secretary (default: $BLUEDIRECTOR_ENV).",
)


def _load_or_exit() -> dict:
    try:
        return load_config()
    except FileNotFoundError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@app.command()
def serve(
    host: str = typer.Option(DEFAULT_HOST),
    port: int = typer.Option(DEFAULT_PORT),
    home: str = typer.Option(
        None,
        "--home",
        help="Secretary home dir (recordings, server cwd). Default: "
        "$BLUEDIRECTOR_HOME or the current directory.",
    ),
    env: str = ENV_OPTION,
    device: Optional[str] = typer.Option(
        None,
        help="Input device index or name substring; overrides config.yaml.",
    ),
    output_device: Optional[str] = typer.Option(
        None,
        help="Output device index or name substring; "
        "overrides config.yaml.",
    ),
    reload: bool = typer.Option(
        False, "--reload", help="Autoreload on code changes (dev mode)."
    ),
    no_auth: bool = typer.Option(
        False,
        "--no-auth",
        help="Explicitly disable authentication (dev/tests). Without "
        "it the server refuses to boot when PortKeeper supplies "
        "no credentials.",
    ),
) -> None:
    """Start the recording HTTP server."""
    if home:
        os.environ["BLUEDIRECTOR_HOME"] = home
    if env:
        os.environ[ENV_ENV_VAR] = env
    if no_auth:
        os.environ["BLUEDIRECTOR_NO_AUTH"] = "1"
    cfg = _load_or_exit()
    spec = device if device is not None else cfg.get("device")
    try:
        resolve_device(spec)  # warn early on a bad device
    except Exception as e:
        typer.echo(f"warning: {e}", err=True)
    os.environ[DEVICE_ENV_VAR] = "" if spec is None else str(spec)
    out_spec = (
        output_device
        if output_device is not None
        else cfg.get("output_device")
    )
    try:
        resolve_device(out_spec, "output")
    except Exception as e:
        typer.echo(f"warning: {e}", err=True)
    os.environ[OUTPUT_DEVICE_ENV_VAR] = (
        "" if out_spec is None else str(out_spec)
    )
    from blue_agent.parent_watch import maybe_watch_parent

    maybe_watch_parent()
    uvicorn.run(
        "bluedirector.voice.server:api",
        host=host,
        port=port,
        reload=reload,
        log_config=service_log_config(),
    )


@app.command()
def stt(
    host: str = typer.Option(DEFAULT_HOST),
    port: int = typer.Option(DEFAULT_STT_PORT),
    model: Optional[str] = typer.Option(
        None, help="HF repo override; default: config stt.model."
    ),
    idle_timeout: Optional[float] = typer.Option(
        None,
        "--idle-timeout",
        help="Idle seconds before the model is dropped from RAM "
        "(0 = never). Default: config stt.idle_timeout_s or 0 "
        "(never unloads).",
    ),
    reload: bool = typer.Option(
        False, "--reload", help="Autoreload on code changes (dev mode)."
    ),
    no_auth: bool = typer.Option(
        False,
        "--no-auth",
        help="Explicitly disable authentication (dev/tests). Without "
        "it the server refuses to boot when PortKeeper supplies "
        "no credentials.",
    ),
) -> None:
    """Start the shared STT service — one whisper model every voice
    stack (dev, beta) transcribes against; it unloads after the idle
    timeout and reloads on the next request."""
    if no_auth:
        os.environ["BLUEDIRECTOR_NO_AUTH"] = "1"
    if model:
        os.environ[STT_MODEL_ENV_VAR] = model
    if idle_timeout is not None:
        os.environ[STT_IDLE_ENV_VAR] = str(idle_timeout)
    from blue_agent.parent_watch import maybe_watch_parent

    maybe_watch_parent()
    uvicorn.run(
        "bluedirector.voice.stt_app:api",
        host=host,
        port=port,
        reload=reload,
        log_config=service_log_config(),
    )


@app.command()
def devices() -> None:
    """List available audio input devices."""
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            typer.echo(
                f"[{i}] {d['name']} "
                f"({d['max_input_channels']} ch, "
                f"{d['default_samplerate']:.0f} Hz)"
            )


@app.command()
def set_device(
    device: str = typer.Argument(
        ..., help="Input device index or name substring."
    ),
    env: str = ENV_OPTION,
) -> None:
    """Save the default microphone to config.yaml."""
    if env:
        os.environ[ENV_ENV_VAR] = env
    idx = resolve_device(device)
    cfg = _load_or_exit()
    cfg["device"] = int(device) if device.lstrip("-").isdigit() else device
    save_config(cfg)
    typer.echo(
        f"Default input device saved: [{idx}] {sd.query_devices(idx)['name']}"
    )


@app.command()
def output_devices() -> None:
    """List available audio output devices."""
    for i, d in enumerate(sd.query_devices()):
        if d["max_output_channels"] > 0:
            typer.echo(
                f"[{i}] {d['name']} "
                f"({d['max_output_channels']} ch, "
                f"{d['default_samplerate']:.0f} Hz)"
            )


@app.command()
def set_output_device(
    device: str = typer.Argument(
        ..., help="Output device index or name substring."
    ),
    env: str = ENV_OPTION,
) -> None:
    """Save the default speaker/headphones to config.yaml."""
    if env:
        os.environ[ENV_ENV_VAR] = env
    idx = resolve_device(device, "output")
    cfg = _load_or_exit()
    cfg["output_device"] = (
        int(device) if device.lstrip("-").isdigit() else device
    )
    save_config(cfg)
    typer.echo(
        f"Default output device saved: [{idx}] "
        f"{sd.query_devices(idx)['name']}"
    )


@app.command()
def status(
    host: str = typer.Option(DEFAULT_HOST),
    port: int = typer.Option(DEFAULT_PORT),
) -> None:
    """Query the running server's recording status."""
    url = f"http://{host}:{port}/recording/status"
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            typer.echo(r.read().decode())
    except OSError as e:
        typer.echo(f"server not reachable at {url}: {e}", err=True)
        raise typer.Exit(1)
