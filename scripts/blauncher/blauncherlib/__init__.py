"""blauncherlib — the Python implementation of the env lifecycle
launcher behind scripts/blauncher/blauncher (the run_blue_director.sh
port, split one file per concern like bdockerlib).

    state.py     Launcher state (ports/env/dirs/flags), the subprocess
                 seam, and the ports-file/.hist/.pgid record helpers.
    services.py  The service table, aliases/roles, env_services, groups.
    sessions.py  The screen_stack shim client (its only call site) and
                 window mechanics (pgid lookup, kill group).
    docker.py    Container detection + bring-up/teardown + log windows.
    keeper.py    Port Keeper daemon + gitserver + identities + grants.
    builders.py  window_env + the per-service launch-command builders.
    ops.py       svc_start/stop/restart/build + the ops dispatcher.
    tailscale.py ts_* — Tailscale Serve mounts (the `tail` service).
    status.py    Health probes + svc_status + run_status.
    launch.py    launch_stack orchestration, attach, stop_stack,
                 windows, browser.
    cli.py       Typer app, flag/ops parsing, validation, main().

Tests address the composed Launcher:

    from blauncherlib import Launcher
"""
import sys as _sys
from pathlib import Path as _Path

# The canonical service metadata + shared helpers (keeper client
# loader, tailscale parsing) live in bdockerlib — same checkout, no
# install step. bdockerlib itself is stdlib-only at import time.
_BDOCKERLIB = _Path(__file__).resolve().parent.parent.parent / "bdocker"
if str(_BDOCKERLIB) not in _sys.path:
    _sys.path.append(str(_BDOCKERLIB))

from .state import LaunchError, LauncherState, die
from .services import ServicesMixin
from .sessions import SessionsMixin
from .docker import DockerMixin
from .keeper import KeeperMixin
from .builders import BuildersMixin
from .ops import OpsMixin
from .tailscale import TailscaleMixin
from .status import StatusMixin
from .launch import LaunchMixin
from .cli import CliMixin


class Launcher(CliMixin, ServicesMixin, SessionsMixin, DockerMixin,
               KeeperMixin, BuildersMixin, OpsMixin, TailscaleMixin,
               StatusMixin, LaunchMixin, LauncherState):
    """The full launcher — every module contributes a concern mixin
    over the shared LauncherState fields."""


# Entry-point names re-exported for callers/tests that address the
# package rather than blauncherlib.cli directly.
from .cli import (_early_meta, _preparse_attach, _preparse_status,  # noqa: E402
                  app, apply_options, main)
