"""Standalone entry point for the Port Keeper HTTP daemon.

Kept out of `cli.py` so the query commands never import fastapi/uvicorn —
those imports cost ~100ms of interpreter startup on every CLI call.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Annotated

import typer

from .settings import ConfigError, load_settings

app = typer.Typer(help="Port Keeper — HTTP server (localhost only)")

ConfigOption = Annotated[
    Path | None,
    typer.Option("--config", help="Path to port_keeper.yaml"),
]
PortOption = Annotated[
    int | None,
    typer.Option("--port", "-p", help="Override the well-known port"),
]


def run_server(config: Path | None = None, port: int | None = None) -> None:
    """Start uvicorn; the heavy fastapi/uvicorn imports live here."""
    import uvicorn

    from .app import create_app

    try:
        settings = load_settings(config)
        if port is not None:
            settings = dataclasses.replace(settings, port=port)
    except ConfigError as exc:
        raise typer.BadParameter(str(exc)) from exc
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port)


@app.command()
def main(config: ConfigOption = None, port: PortOption = None) -> None:
    """Run the Port Keeper HTTP server (localhost only)."""
    run_server(config=config, port=port)
