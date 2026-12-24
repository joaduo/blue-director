"""Session env allowlist — the only environment a spawned agent CLI sees.

Dispatched sessions (``devin acp`` / ``claude``) must NOT inherit the
sidecar's environment: the PortKeeper identity key, master keys and any
secret exported by ``netaccess.export_secrets`` (DEVIN_API_KEY,
GROQ_API_KEY, GITHUB_TOKEN, ...) would leak into agent subprocesses.
The broker therefore builds the child env explicitly through this
module — same-user and sudo spawns alike — and the libexec wrappers
re-apply the filter post-sudo as a second, defensive scrub (the
sudoers ``env_keep`` list, generated from this same module, could
drift).

The allowlist has three layers:

- session base — HOME/USER/LOGNAME/SHELL/PATH/LANG/LC_*/TMPDIR/TERM/TZ,
  display+agent plumbing (DISPLAY, XAUTHORITY, XDG_RUNTIME_DIR,
  SSH_AUTH_SOCK) and HTTP(S) proxies.
- backend auth — ``ANTHROPIC_*`` / ``CLAUDE_*`` for the claude CLI,
  ``OPENCODE_*`` for opencode's own env override. devin's auth never
  travels by env: the ACP ``authenticate`` handshake carries the API
  key over stdin JSON-RPC.
- broker-deliberate — vars the broker itself exports for the spawn
  chain (``BLUE_AGENT_RUN_AS`` / ``BLUE_AGENT_CLAUDE_PATH``), kept
  explicit so config knobs (BLUE_AGENT_STATE_DIR, BLUE_DEVIN_PATH,
  ...) stay broker-side.

Everything else is never propagated: ``PKEEPER_*`` (the sidecar's
identity key is the main leak), master keys, and any ``*_KEY`` /
``*_TOKEN`` / ``*_SECRET`` not named above — allowlist membership is
by name, not by value.

The sudoers ``env_keep`` line is GENERATED from this module
(``sudoers_env_keep``, consumed by ``bsec.users.sudoers_fragment``), so
the broker filter and the sudo filter share one source. It excludes
the vars ``env_reset`` already supplies correctly for the target user —
keeping the caller's HOME or TMPDIR through sudo would hand the agent
wrong values, which is worse than dropping them.
"""

from __future__ import annotations

import os

# Exact names any spawned session may see.
SESSION_ENV_NAMES = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PATH",
    "LANG",
    "TMPDIR",
    "TERM",
    "TZ",
    # Headed/gui + ssh-agent plumbing (break-glass sessions can run
    # headed software; git-over-ssh needs the agent socket).
    "DISPLAY",
    "XAUTHORITY",
    "XDG_RUNTIME_DIR",
    "SSH_AUTH_SOCK",
    # Toolchain proxies, both casings.
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

# Name prefixes any spawned session may see:
#   LC_*         locale
#   ANTHROPIC_*  claude auth (ANTHROPIC_API_KEY/AUTH_TOKEN/BASE_URL)
#   CLAUDE_*     claude CLI + SDK (CLAUDE_CONFIG_DIR, CLAUDE_CODE_*,
#                CLAUDE_AGENT_*)
#   OPENCODE_*   opencode's own env namespace (OPENCODE_API_KEY override,
#                OPENCODE_CONFIG_*) — third-party provider keys
#                (OPENROUTER_API_KEY, OPENAI_API_KEY, ...) stay out:
#                `opencode auth login` is the credential path for those.
SESSION_ENV_PREFIXES = (
    "LC_",
    "ANTHROPIC_",
    "CLAUDE_",
    "OPENCODE_",
)

# Vars the broker exports deliberately for the spawn chain — the
# claude-sdk-runas shim consumes them. Other BLUE_AGENT_* knobs are
# broker config and stay out (exact names, no prefix).
SESSION_ENV_BROKER_VARS = (
    "BLUE_AGENT_RUN_AS",
    "BLUE_AGENT_CLAUDE_PATH",
    # Container-runtime marker — non-secret; the runas shims and
    # setup scripts key their self-user checks on it.
    "BLUE_AGENT_DOCKER",
    # Secretary conversation the session is bound to — non-secret;
    # secretary-tools forwards it so conversation-scoped tools act on
    # the dispatching conversation, not the globally active one.
    "BLUE_CONVERSATION_ID",
    # Broker-set when the spawned CLI can end up uid 0 (dockerized
    # self-user runtimes exec as root): the claude CLI refuses
    # --dangerously-skip-permissions as root unless the env declares
    # itself a sandbox — the container/dedicated user IS the boundary.
    "IS_SANDBOX",
)

_ALLOWED_NAMES = frozenset(SESSION_ENV_NAMES + SESSION_ENV_BROKER_VARS)


def session_allowed(name: str) -> bool:
    """Whether an env var name may reach a spawned agent session."""
    return name in _ALLOWED_NAMES or name.startswith(SESSION_ENV_PREFIXES)


def session_env(
    extra: "dict[str, str] | None" = None,
    environ: "dict[str, str] | None" = None,
) -> dict[str, str]:
    """The child env for a spawned session — allowlist filter over the
    caller's env, then ``extra`` (broker-deliberate vars) applied."""
    src = os.environ if environ is None else environ
    env = {k: v for k, v in src.items() if session_allowed(k)}
    env.update(extra or {})
    return env


def masked_env(
    extra: "dict[str, str] | None" = None,
    environ: "dict[str, str] | None" = None,
) -> dict[str, str]:
    """Every inherited name present, non-allowlisted values emptied.

    For spawns whose env merges OVER the parent's rather than
    replacing it — the claude-agent-sdk builds ``{**os.environ,
    **options.env}``, so this map is the only way to keep inherited
    secrets out short of mutating the process env. The libexec
    wrapper's scrub still sees only allowlisted names downstream.
    """
    src = os.environ if environ is None else environ
    env = {k: (v if session_allowed(k) else "") for k, v in src.items()}
    env.update(extra or {})
    return env


# Vars sudo's env_reset already supplies correctly for the TARGET user
# (HOME/USER/LOGNAME/SHELL from passwd, PATH via secure_path), plus
# per-user locations whose caller value is simply wrong for another
# account (TMPDIR, XDG_RUNTIME_DIR, SSH_AUTH_SOCK, XAUTHORITY). They
# stay OUT of env_keep: preserving them would carry the caller's
# values into the agent env.
_SUDO_MANAGED = frozenset(
    {
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "PATH",
        "TMPDIR",
        "XDG_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
        "XAUTHORITY",
    }
)


def sudoers_env_keep() -> str:
    """The ``env_keep`` token list for the sudoers fragment — the
    session allowlist minus ``_SUDO_MANAGED``, prefixes as ``*`` globs.
    """
    names = [n for n in SESSION_ENV_NAMES if n not in _SUDO_MANAGED]
    globs = [p + "*" for p in SESSION_ENV_PREFIXES]
    return " ".join([*names, *SESSION_ENV_BROKER_VARS, *globs])


def _scrub_pattern() -> str:
    """``case`` alternation matching every allowlisted name."""
    names = "|".join([*SESSION_ENV_NAMES, *SESSION_ENV_BROKER_VARS])
    globs = "|".join(p + "*" for p in SESSION_ENV_PREFIXES)
    return f"{names}|{globs}"


# Defensive env scrub embedded in the libexec wrapper/probe templates
# (bsec.users). Runs before the wrappers re-derive HOME/USER/etc.: the
# real allowlist filter already happened at the spawn point, so this is
# the second net — env_keep drift or a same-user exec can never leak
# sidecar credentials (PKEEPER_*, *_KEY/_TOKEN/_SECRET off the
# allowlist) into a session. ``set -f`` keeps glob-looking garbage
# tokens from expanding; the name-shape guard must run first because
# `unset` on a malformed name is fatal under `set -e`.
ENV_SCRUB_SH = f"""\
# Env scrub — keep only the session allowlist (generated from
# blue_agent.session_env; edit the allowlist there, not here).
set -f
for _v in $(env | cut -d= -f1); do
    case "$_v" in
        ''|*[!A-Za-z_0-9]*) ;;
        {_scrub_pattern()}) ;;
        *) unset "$_v" ;;
    esac
done
set +f
unset _v
"""
