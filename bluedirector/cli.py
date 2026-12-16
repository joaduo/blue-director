"""Typer entry point: `serve` (agent server) and `chat` (debug CLI)."""

import json
import os
import threading

import httpx
import typer
import uvicorn

from .config import ENV_ENV_VAR, load_config
from .secretary import BACKENDS, config_backend
from .voice.cli import app as voice_app

app = typer.Typer(help="bluedirector secretary agent.")
app.add_typer(
    voice_app, name="voice", help="Local voice-command server (:8765)."
)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8766


def _default_port(cfg: dict | None = None) -> int:
    if cfg is None:
        cfg = load_config()
    return int((cfg.get("agent") or {}).get("port", DEFAULT_PORT))


def _load_or_exit() -> dict:
    try:
        return load_config()
    except FileNotFoundError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1) from e


@app.command()
def serve(
    host: str = typer.Option(DEFAULT_HOST),
    port: int = typer.Option(None, help="Default: agent.port or 8766."),
    home: str = typer.Option(
        None,
        "--home",
        help="Secretary home dir (state dir, server cwd). Default: "
        "$BLUEDIRECTOR_HOME or the current directory.",
    ),
    env: str = typer.Option(
        None,
        "--env",
        help="Env name — selects <env>.config.yaml/<env>.agent_config"
        ".yaml in ~/.config/blue-secretary (default: $BLUEDIRECTOR_ENV).",
    ),
    reload: bool = typer.Option(
        False, "--reload", help="Autoreload on code changes."
    ),
    no_auth: bool = typer.Option(
        False,
        "--no-auth",
        help="Explicitly disable authentication (dev/tests). Without "
        "it the server refuses to boot when PortKeeper supplies "
        "no credentials.",
    ),
) -> None:
    """Start the secretary agent server."""
    if home:
        os.environ["BLUEDIRECTOR_HOME"] = home
    if env:
        os.environ[ENV_ENV_VAR] = env
    if no_auth:
        os.environ["BLUEDIRECTOR_NO_AUTH"] = "1"
    cfg = _load_or_exit()
    selected = config_backend(cfg).lower()
    if selected not in BACKENDS:
        # Fail clean instead of a lifespan traceback (e.g. a config
        # still saying `backend: gemini`).
        removed = (
            " — the Gemini backend was removed; use blue-agent"
            if selected == "gemini"
            else ""
        )
        typer.echo(
            f"error: unknown secretary backend {selected!r} (expected "
            f"{' | '.join(BACKENDS)}){removed}",
            err=True,
        )
        raise typer.Exit(1)
    from .log_setup import service_log_config
    from blue_agent.parent_watch import maybe_watch_parent

    maybe_watch_parent()

    uvicorn.run(
        "bluedirector.server:api",
        host=host,
        port=port or _default_port(cfg),
        reload=reload,
        log_config=service_log_config(),
    )


def _format_event(ev: dict) -> str:
    t = ev.get("type")
    if t == "user_message":
        return f"[{ev.get('source')}] {ev.get('text')}"
    if t == "agent_message":
        return f"agent> {ev.get('text')}"
    if t == "tool_call":
        return f"[tool] {ev.get('name')}({json.dumps(ev.get('args'))})"
    if t == "draft_created":
        return f"[draft] {ev.get('path')}"
    if t == "agent_started":
        return (
            f"[agent] started {ev.get('dispatch_id')} "
            f"{ev.get('blue_id')} -> {ev.get('project')}"
        )
    if t == "agent_finished":
        return (
            f"[agent] finished {ev.get('blue_id')} "
            f"({ev.get('exit_kind')})"
        )
    if t == "agent_interrupted":
        return f"[agent] interrupted {ev.get('blue_id')}"
    if t == "agent_permission":
        return f"[agent] permission? {ev.get('blue_id')}"
    return f"[{t}] {json.dumps(ev)}"


@app.command()
def chat(
    host: str = typer.Option(DEFAULT_HOST),
    port: int = typer.Option(None),
) -> None:
    """Interactive debug client: type messages, watch server events."""
    base = f"http://{host}:{port or _default_port()}"
    ws_ok = threading.Event()

    def listen() -> None:
        import websocket

        try:
            ws = websocket.create_connection(f"ws://{host}:{port or _default_port()}/events")
        except Exception as e:
            typer.echo(f"(events unavailable: {e})")
            return
        ws_ok.set()
        try:
            while True:
                ev = json.loads(ws.recv())
                typer.echo(_format_event(ev))
        except Exception:
            typer.echo("(events disconnected)")

    threading.Thread(target=listen, daemon=True).start()
    ws_ok.wait(timeout=2)

    typer.echo("bluedirector chat — /quit to exit, /history /tasks /reset")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if not line:
            continue
        if line.startswith("/"):
            if not _slash(line, base):
                break
            continue
        try:
            r = httpx.post(f"{base}/chat", json={"text": line}, timeout=120)
            r.raise_for_status()
            if not ws_ok.is_set():
                typer.echo(f"agent> {r.json()['reply']}")
        except Exception as e:
            typer.echo(f"error: {e}")


def _slash(line: str, base: str) -> bool:
    """Returns False to quit."""
    cmd = line.split()[0]
    try:
        if cmd == "/quit":
            return False
        if cmd in ("/reset", "/new"):
            r = httpx.post(f"{base}/conversations/new", json={}, timeout=10)
            r.raise_for_status()
            typer.echo(f"(new conversation {r.json().get('ref')})")
        elif cmd == "/conversations":
            parts = line.split(maxsplit=1)
            params = {"date": parts[1]} if len(parts) > 1 else {}
            r = httpx.get(
                f"{base}/conversations", params=params, timeout=10
            )
            for c in r.json().get("conversations", []):
                title = c.get("title") or "(untitled)"
                typer.echo(
                    f"  {c['ref']} {title} "
                    f"msgs={c['msg_count']} {c.get('last_ts') or ''}"
                )
        elif cmd == "/resume":
            parts = line.split(maxsplit=1)
            ref = parts[1] if len(parts) > 1 else "latest"
            r = httpx.post(
                f"{base}/conversations/resume",
                json={"ref": ref},
                timeout=10,
            )
            r.raise_for_status()
            typer.echo(f"(resumed {r.json().get('ref')})")
        elif cmd == "/rename":
            parts = line.split(maxsplit=2)
            if len(parts) < 3:
                typer.echo("usage: /rename <ref> <title>")
            else:
                r = httpx.post(
                    f"{base}/conversations/rename",
                    json={"ref": parts[1], "title": parts[2]},
                    timeout=10,
                )
                r.raise_for_status()
                typer.echo(f"(renamed {r.json().get('ref')})")
        elif cmd == "/history":
            r = httpx.get(f"{base}/conversation", timeout=10)
            for m in r.json()["messages"]:
                typer.echo(f"  {m['role']:>6} [{m['source']}] {m['text']}")
        elif cmd == "/tasks":
            r = httpx.get(f"{base}/agents/sessions", timeout=10)
            for t in r.json()["sessions"]:
                typer.echo(
                    f"  {t['blue_id']} {t['state']} "
                    f"{t.get('project') or ''} {t.get('plan_path') or ''}"
                )
        else:
            typer.echo(f"unknown command: {cmd}")
    except Exception as e:
        typer.echo(f"error: {e}")
    return True
