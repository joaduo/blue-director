"""Echo secretary stack for the Android e2e tests, served under ``/agent``.

The phone talks to one base URL and reaches the secretary under
``{base}/agent`` (in production a proxy strips the prefix; the web
client's vite dev server does the same). ``bluedirector serve`` has no
prefix, so this launcher wraps the same ASGI app with a path rewrite.

The echo plumbing is the current-stack shape, not the retired
``BLUEDIRECTOR_BACKEND``/``BLUEDIRECTOR_ECHO`` envs: a ``blue-agent
serve`` secagent sidecar hosts the deterministic ``echo-acp`` agent
(verbatim echo, ``!sleep``/``!fail``/``!reply``, ``ECHO_ACP_SCRIPT``)
and the throwaway home's ``agent_config.yaml`` points the secretary at
it — the same seed ``blueclient/e2e/agent.sh`` writes.

Run by scripts/e2e_android.sh with HOME/BLUEDIRECTOR_HOME pointed at a
throwaway dir and PYTHONPATH at the repo root:

    python e2e_agent.py --port <port> [--secagent-port <port>]
"""
import argparse
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PREFIX = "/agent"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _seed_agent_config(secagent_port: int) -> None:
    """The ``agent_config.yaml`` seed ``blueclient/e2e/agent.sh``
    writes — conversations run on the echo ACP agent through the
    sidecar. HOME is already the throwaway dir, so
    ``~/.config/blue-secretary`` lands inside it."""
    cfg_dir = Path.home() / ".config" / "blue-secretary"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "agent_config.yaml").write_text(
        "agent:\n"
        "  secretary:\n"
        "    agent: echo\n"
        f"    url: http://127.0.0.1:{secagent_port}\n"
        # Fast polls keep the turn latency close to the old echo
        # backend's; the directives' granularity stays observable.
        "    poll_s: 0.05\n"
    )


def _wait_http(url: str, proc: "subprocess.Popen[bytes]", what: str) -> None:
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(
                f"{what} exited during boot (code {proc.returncode})"
            )
        try:
            with urllib.request.urlopen(url, timeout=1):
                return
        except OSError:
            time.sleep(0.1)
    raise RuntimeError(f"{what} not healthy after 15s")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument(
        "--secagent-port",
        type=int,
        default=0,
        help="Sidecar port; default picks a free ephemeral one.",
    )
    args = parser.parse_args()

    secagent_port = args.secagent_port or _free_port()
    _seed_agent_config(secagent_port)

    # Secagent sidecar — echo-acp procs are spawned by its broker, so
    # it must run as its own process (each of the two servers owns a
    # uvicorn loop). Journals + session index stay under the throwaway
    # home, like agent.sh's BLUE_AGENT_STATE_DIR.
    home = os.environ.get("BLUEDIRECTOR_HOME") or str(Path.home())
    sidecar = subprocess.Popen(
        [
            sys.executable, "-m", "blue_agent.cli", "serve",
            "--port", str(secagent_port), "--no-auth",
        ],
        env={
            **os.environ,
            "BLUE_AGENT_STATE_DIR": str(Path(home) / "blue-agent-state"),
            # If we die uncatchably (SIGKILL/SIGHUP), the sidecar
            # notices and exits instead of leaking.
            "BLUE_PARENT_PID": str(os.getpid()),
        },
    )
    try:
        # The director's first turn must not race the sidecar's boot.
        _wait_http(
            f"http://127.0.0.1:{secagent_port}/config", sidecar, "secagent sidecar"
        )

        # Same switches as `bluedirector serve --no-auth`, plus the
        # sidecar pointer and the launcher's frozen version stamp
        # (deterministic, and immune to git safe.directory refusals
        # under the redirected HOME). Set before the server import —
        # auth.gate_kwargs resolves once there.
        os.environ["BLUEDIRECTOR_NO_AUTH"] = "1"
        os.environ["BLUEBUTTON_SECAGENT_URL"] = (
            f"http://127.0.0.1:{secagent_port}"
        )
        os.environ.setdefault(
            "BLUE_REPO_SHA", "0123456789abcdef0123456789abcdef01234567"
        )
        os.environ.setdefault("BLUE_REPO_BRANCH", "e2e-stack")
        os.environ.setdefault("BLUE_REPO_DATE", "2026-01-02T03:04:05+00:00")
        os.environ.setdefault("BLUE_REPO_DIRTY", "0")

        import uvicorn

        from bluedirector.server import api

        async def app(scope, receive, send):
            if scope["type"] in ("http", "websocket"):
                path = scope["path"]
                if path == PREFIX or path.startswith(PREFIX + "/"):
                    stripped = path[len(PREFIX):] or "/"
                    scope = dict(
                        scope, path=stripped, raw_path=stripped.encode()
                    )
            await api(scope, receive, send)

        uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    finally:
        # The runner kills us with SIGTERM: uvicorn shuts down
        # gracefully, then the sidecar goes too — no leaked broker
        # holding its port across runs.
        sidecar.terminate()
        try:
            sidecar.wait(timeout=10)
        except subprocess.TimeoutExpired:
            sidecar.kill()


if __name__ == "__main__":
    main()
