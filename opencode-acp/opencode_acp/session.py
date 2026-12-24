"""One OpenCode session on a shared `opencode acp` connection.

`DevinSession` drives the ACP surface OpenCode speaks natively —
`session/new`/`load`/`prompt`/`cancel`, `session/set_mode`,
`session/set_config_option` (the ``model`` select) and the
`session/update` notification stream normalize identically. Only the
backend-specific bits differ:

- modes: OpenCode's ``mode`` select offers ``build`` (default — full
  tool execution per configured permissions, the bypass equivalent)
  and ``plan`` (read-only planning); there is no separate bypass mode.
- fork: OpenCode advertises its own ``sessionCapabilities.fork`` whose
  anchor model doesn't map onto the `_cognition.ai/revert/*` step
  surface — steps/fork are refused cleanly instead of silently
  misbinding.
"""
from devin_acp.session import DevinSession

# `session/set_mode` vocabulary — verified against opencode 2.6.x.
OPENCODE_MODES = ("build", "plan")


class OpencodeSession(DevinSession):
    """DevinSession with OpenCode's mode table and no revert/fork
    extension — the broker refuses steps/fork on non-callable attrs."""

    VALID_MODES = OPENCODE_MODES
    list_steps = None
    fork_from_step = None
