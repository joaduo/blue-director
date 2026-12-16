"""The director app's typed state bag — mounted as ``api.state``.

``FastAPI.state`` is a stringly-typed attribute bag by default; the
director replaces it with this ``AppState`` dataclass at import time
(``server`` assigns ``api.state = state``) and populates the wired
fields during lifespan. Every module — routes and the bus runtime
alike — reads the one ``state`` singleton; tests poke fields
directly (``api.state.bus =`` hits this same object).

None of the wiring fields are required at construction: tests build
a bare ``AppState`` and set only what a case exercises.
"""

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Optional

if TYPE_CHECKING:
    from .sidecar_client import BlueClient
    from .conversation import Conversation
    from .dispatcher import BlueRunner, SessionRegistry
    from .events import EventBus
    from .projects import AgentProjectsRegistry, ProjectRegistry
    from .secretary import Secretary
    from .sessions import SessionStore
    from .take_intake import TakeIntake


@dataclass
class AppState:
    """Everything lifespan wires onto the app — typed fields instead
    of a bare ``State`` attribute bag."""

    # -- lifespan wiring ---------------------------------------------------
    bus: Optional["EventBus"] = None
    conversation: Optional["Conversation"] = None
    runner: Optional["BlueRunner"] = None
    client: Optional["BlueClient"] = None
    projects: "Optional[ProjectRegistry | AgentProjectsRegistry]" = None
    projects_src: Optional[dict] = None
    secretary: Optional["Secretary"] = None
    sessions: Optional["SessionStore"] = None
    takes: Optional["TakeIntake"] = None
    apply_runtime_config: Optional[Callable[[dict], dict]] = None
    # The runner's dispatch registry — the ``/tasks`` alias reads it.
    registry: Optional["SessionRegistry"] = None

    # -- live bookkeeping ---------------------------------------------------
    # speech_assign bookkeeping: server-wide TTS mute + per-turn
    # speaker targets {turn_id: {"target", "source", "submitter"}}.
    speak_muted: bool = False
    assignments: dict = field(default_factory=dict)
    # The client that most recently started a user turn (presence
    # info; a tie-break of automated-turn speaker selection).
    last_active: Optional[str] = None
    # Per-client focus + activity (docs/reference/event-bus.md §11).
    client_focus: OrderedDict = field(default_factory=OrderedDict)
    client_activity: OrderedDict = field(default_factory=OrderedDict)
    conversation_activity: OrderedDict = field(default_factory=OrderedDict)
    speech_cfg: dict = field(default_factory=dict)
    # ``GET /version`` answer memo — frozen at first call.
    version: Optional[dict] = None

    @property
    def _state(self) -> dict:
        """Starlette ``State`` compat — the stock bag keeps
        attributes in ``self._state``; tests snapshot/restore the
        mounted state through it. Here the attributes live in
        ``__dict__`` itself."""
        return self.__dict__


#: The one app state — ``server.api.state`` is this object.
state = AppState()
