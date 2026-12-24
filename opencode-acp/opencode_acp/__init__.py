"""opencode-acp — asyncio client for OpenCode's native ACP interface.

Spawns `opencode acp` (Agent Client Protocol, JSON-RPC 2.0 over NDJSON
stdio) — the same wire shape `devin acp` speaks, so the multiplexed
transport and normalized session surface come from `devin-acp` with
OpenCode's auth model (out-of-band `opencode auth login`), mode table
(``build``/``plan``) and no revert/fork extension.
"""
from devin_acp import (
    ACP_MIN_PROTOCOL_VERSION,
    ACP_PROTOCOL_VERSION,
    DEFAULT_ACP_WRAPPER,
    AcpError,
    MemoryStore,
    SessionConfig,
    SessionStore,
    flatten_model_options,
    model_config_option,
)

from .acp import (
    OPENCODE_AUTH_ENV,
    OpencodeConnection,
    opencode_auth_path,
    opencode_auth_state,
)
from .session import OPENCODE_MODES, OpencodeSession

__all__ = [
    "ACP_MIN_PROTOCOL_VERSION",
    "ACP_PROTOCOL_VERSION",
    "DEFAULT_ACP_WRAPPER",
    "AcpError",
    "MemoryStore",
    "OPENCODE_AUTH_ENV",
    "OPENCODE_MODES",
    "OpencodeConnection",
    "OpencodeSession",
    "SessionConfig",
    "SessionStore",
    "flatten_model_options",
    "model_config_option",
    "opencode_auth_path",
    "opencode_auth_state",
]
