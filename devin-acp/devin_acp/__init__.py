"""devin-acp — asyncio client for the Devin CLI's ACP interface.

Spawn `devin acp` (Agent Client Protocol, JSON-RPC over NDJSON stdio),
multiplex any number of sessions over one subprocess, and consume
normalized neutral events — or plug in an `event_adapter` to translate
them into your own vocabulary.
"""
from .acp import (
    ACP_MIN_PROTOCOL_VERSION,
    ACP_PROTOCOL_VERSION,
    DEFAULT_ACP_WRAPPER,
    AcpConnection,
    AcpError,
    SessionRequestHandler,
    SessionUpdateHandler,
    devin_api_key,
    devin_credentials_path,
    flatten_model_options,
    model_config_option,
)
from .session import (
    DEVIN_MODES,
    DevinSession,
    EventAdapter,
    MemoryStore,
    SessionConfig,
    SessionStore,
)

__all__ = [
    "ACP_MIN_PROTOCOL_VERSION",
    "ACP_PROTOCOL_VERSION",
    "DEFAULT_ACP_WRAPPER",
    "AcpConnection",
    "AcpError",
    "DEVIN_MODES",
    "DevinSession",
    "EventAdapter",
    "MemoryStore",
    "SessionConfig",
    "SessionRequestHandler",
    "SessionStore",
    "flatten_model_options",
    "model_config_option",
    "SessionUpdateHandler",
    "devin_api_key",
    "devin_credentials_path",
]
