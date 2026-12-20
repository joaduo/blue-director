"""Secretary: per-conversation agent (ACP) sessions + tools + conversation glue.

Every conversation is served by its own coding-agent session on the
secagent sidecar (``blue-agent serve``) — the agent + model are chosen
per conversation (``new_session(agent=, model=)``) and persisted in its
records. The persona comes from the secretary home (``AGENTS.md`` +
``.devin/rules``), not from this module; tools are reached by the agent
CLI over REST ``/tools/*``. Tests run the ``echo`` ACP agent (the
``echo-acp`` package) through the same pipeline.
"""

from .checkout import CheckoutMixin
from .core import (
    ActiveConversationError,
    BACKENDS,
    ConvContext,
    ConversationChoiceError,
    CoreMixin,
    ModeConflictError,
    TITLE_REMINDER_NOTE,
    _sentence_deltas,
    config_backend,
)
from .fork import ForkError, ForkMixin
from .oncall import ONCALL_TAG, ONCALL_TITLE, OncallMixin
from .plans import PlansMixin
from .tools import ToolsMixin
from .waits import WaitsMixin

__all__ = [
    "ActiveConversationError",
    "BACKENDS",
    "ConvContext",
    "ConversationChoiceError",
    "ForkError",
    "ModeConflictError",
    "ONCALL_TAG",
    "ONCALL_TITLE",
    "Secretary",
    "TITLE_REMINDER_NOTE",
    "_sentence_deltas",
    "config_backend",
]


class Secretary(
    CoreMixin,
    WaitsMixin,
    OncallMixin,
    PlansMixin,
    CheckoutMixin,
    ToolsMixin,
    ForkMixin,
):
    """Owns the conversations, the backend chats and the tools.

    Every open conversation is a :class:`ConvContext` (session file, records,
    backend chat, turn lock, prompt queue); ``self._ctx`` is the
    *current* one. Turns run against their own ``ConvContext`` and serialize
    on its turn lock, so ``resume``/``new_session`` switch immediately
    even mid-turn — the running turn finishes in its conversation.

    ``respond`` is synchronous — call it from a worker thread
    (``asyncio.to_thread``) or any background thread.
    """
