"""Typer CLI for blue-agent — `serve` runs the FastAPI app; `list`,
`status` and `events` read journals offline (no server needed)."""
import asyncio
import json

import typer

from .broker import BlueBroker, BlueError
from .journal import SessionIndex, read_events

app = typer.Typer(help="blue-agent — orchestrate Devin + Claude CLI sessions")


def _run(coro):
    return asyncio.run(coro)


@app.command()
def serve(
    port: int = typer.Option(8765, "--port", "-p"),
    host: str = typer.Option("127.0.0.1", "--host"),
    config: str = typer.Option(
        None,
        "--config",
        help="JSON file with agent_users / agent_user_setup_scripts / "
        "devin_path / claude_path (resolved by blue-director)",
    ),
    no_auth: bool = typer.Option(
        False,
        "--no-auth",
        help="Disable the Bearer gate (dev/tests only) — same as "
        "BLUE_AGENT_NO_AUTH=1. Without it and without a resolvable "
        "access token every request gets 401.",
    ),
):
    """Run the blue-agent API server (FastAPI + uvicorn)."""
    import json as _json
    import logging
    import os

    import uvicorn

    from .api import create_app
    from .netaccess import NO_AUTH_ENV
    from .parent_watch import maybe_watch_parent

    maybe_watch_parent()

    if no_auth:
        os.environ[NO_AUTH_ENV] = "1"

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    kwargs: dict = {}
    if config:
        data = _json.loads(open(config, encoding="utf-8").read())
        kwargs = {
            "agent_users": data.get("agent_users"),
            "agent_user_scripts": data.get("agent_user_setup_scripts"),
            "devin_path": data.get("devin_path"),
            "claude_path": data.get("claude_path"),
            "opencode_path": data.get("opencode_path"),
        }
        for key in (
            "loop_guard_enabled",
            "loop_guard_max_noops",
            "loop_guard_window_s",
            "acp_idle_timeout_s",
            "process_sweep_enabled",
            "process_sweep_settle_s",
            "process_sweep_user_delay_s",
            "process_sweep_ignore",
        ):
            if data.get(key) is not None:
                kwargs[key] = data[key]
    uvicorn.run(create_app(BlueBroker(**kwargs)), host=host, port=port)


@app.command("list")
def list_cmd(cwd: str = typer.Option(..., "--cwd", "-c", help="Project directory")):
    """List `.blue_agent` journals in a project (offline)."""
    from .journal import list_journals

    sessions = list_journals(cwd)
    if not sessions:
        typer.echo("no sessions")
        return
    for s in sessions:
        typer.echo(
            f"{s.get('blue_id')}  [{s.get('agent')}]  {s.get('state')}  "
            f"{s.get('title') or s.get('name') or ''}"
        )


@app.command()
def status(
    blue_id: str = typer.Option(..., "--blue-id", "-b"),
):
    """Show session status (offline journal read + live state if attached)."""
    broker = BlueBroker()

    async def go():
        try:
            return await broker.status(blue_id)
        finally:
            await broker.shutdown()

    try:
        typer.echo(json.dumps(_run(go()), indent=2, ensure_ascii=False))
    except BlueError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@app.command()
def events(
    blue_id: str = typer.Option(..., "--blue-id", "-b"),
    since: int = typer.Option(0, "--since", "-s", help="Only seq > N"),
    raw: bool = typer.Option(False, "--raw", help="Dump raw JSONL lines"),
):
    """Print journal events for a session (offline)."""
    index = SessionIndex()
    resolved = index.resolve(blue_id)
    if resolved is None:
        typer.echo(f"error: unknown session {blue_id!r}", err=True)
        raise typer.Exit(1)
    path, _agent = resolved
    if raw:
        typer.echo(path.read_text(encoding="utf-8"), nl=False)
        return
    for frame in read_events(path, since):
        typer.echo(
            json.dumps(
                {"seq": frame.get("seq"), "kind": frame.get("kind"), "data": frame.get("data")},
                ensure_ascii=False,
            )
        )


@app.command()
def agents():
    """List supported agents."""
    typer.echo("devin, claude, echo, opencode")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
