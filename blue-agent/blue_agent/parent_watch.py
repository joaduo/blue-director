"""Opt-in watchdog: a server exits when its spawner dies.

Launcher cleanup (finally blocks, EXIT traps) cannot cover every way
the spawner dies — SIGKILL, SIGHUP, a closed terminal, a killed
window shell — so a server started with BLUE_PARENT_PID=<spawner pid>
shuts itself down instead of leaking. The check combines reparenting
(getppid change) with liveness of the recorded pid, because launchers
may sit behind wrappers (`uv run`) that keep the direct parent alive
after the owner is gone.
"""
import os
import signal
import threading
import time

ENV_VAR = "BLUE_PARENT_PID"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def watch_parent(pid: int) -> None:
    """SIGTERM self once `pid` is dead or we are reparented."""
    parent = os.getppid()

    def _loop() -> None:
        while os.getppid() == parent and _alive(pid):
            time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_loop, daemon=True).start()


def maybe_watch_parent() -> None:
    """Arm the watchdog when BLUE_PARENT_PID is set."""
    raw = os.environ.get(ENV_VAR)
    if raw:
        watch_parent(int(raw))
