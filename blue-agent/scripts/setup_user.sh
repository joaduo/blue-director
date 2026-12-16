#!/bin/bash
# setup_user — idempotent upkeep of an agent user's environment.
#
# Runs as the orchestrator user — it CANNOT write into the
# agent's home (no sudo -u for arbitrary commands; the sudoers surface
# is wrapper-only by design). What it does:
#
#   1. Verifies the OS user + home exist (created once by
#      `bsec user add`).
#   2. Verifies the session's backend CLI is usable for the agent:
#      devin (macOS: the system-wide Devin.app binary; Linux: per-user
#      install under the agent home) or claude (shared bsec-managed
#      binary — the SDK bundles the CLI, no per-user install).
#   3. Checks system tools and EXTRA_TOOLS availability, warning on
#      gaps. Actual installs are customization territory: override
#      this script via agent_user_setup_scripts, or have the agent
#      self-install during its first session.
#
# Env contract:
#   AGENT_USER, AGENT_HOME, PROJECT_NAME, PROJECT_PATH, REPO_SOURCE
#   AGENT_BACKEND   devin|claude — backend this run provisions
#                   (default: devin; the broker dedupes per backend)
#   AGENT_CLI_PATH  resolved binary for AGENT_BACKEND's wrapped spawn
#   DEVIN_PATH, CLAUDE_PATH   resolved binaries for both backends
#   EXTRA_TOOLS     space-separated tool names, may be empty
set -euo pipefail

: "${AGENT_USER:?}" "${AGENT_HOME:?}" "${AGENT_BACKEND:=devin}"

fail() { echo "setup_user: ERROR: $*" >&2; exit 1; }
warn() { echo "setup_user: WARN: $*"; }

id "$AGENT_USER" >/dev/null 2>&1 \
    || fail "user '$AGENT_USER' does not exist — run \`bsec user add $AGENT_USER\` first"
[ -d "$AGENT_HOME" ] || fail "home $AGENT_HOME missing for $AGENT_USER"
[ -d "$AGENT_HOME/projects" ] \
    || warn "projects dir $AGENT_HOME/projects missing — re-run \`bsec user add $AGENT_USER\`"

# -- backend CLI -----------------------------------------------------------------
# AGENT_CLI_PATH is what the wrapped spawn execs; DEVIN_PATH/CLAUDE_PATH
# expose both resolved paths for scripts provisioning per-backend
# tooling. Binary presence is verified orchestrator-side; auth is NOT
# checkable from here (agent-private home) — claude auth is probed
# through the args-pinned claude-auth-check sudoers entry, same chain
# the broker's pre-dispatch readiness check uses.
case "$AGENT_BACKEND" in
    devin)
        DEVIN_PATH="${DEVIN_PATH:-${AGENT_CLI_PATH:-}}"
        : "${DEVIN_PATH:?}"
        if [ "$(uname -s)" = "Darwin" ]; then
            [ -x "$DEVIN_PATH" ] \
                || fail "devin binary not executable: $DEVIN_PATH"
        elif [ "${BLUE_AGENT_DOCKER:-}" = "1" ]; then
            # Container user: the image installs devin on PATH.
            command -v devin >/dev/null 2>&1 \
                || warn "devin CLI missing (expected on image PATH)"
        else
            AGENT_DEVIN="$AGENT_HOME/.local/bin/devin"
            [ -x "$AGENT_DEVIN" ] \
                || warn "devin CLI missing for $AGENT_USER (expected $AGENT_DEVIN)"
        fi
        ;;
    claude)
        CLAUDE_PATH="${CLAUDE_PATH:-${AGENT_CLI_PATH:-}}"
        : "${CLAUDE_PATH:?}"
        # warn, not fail: the broker's pre-dispatch readiness gate is
        # the fail-closed boundary — provisioning both backends here
        # must not break devin-only installs.
        [ -x "$CLAUDE_PATH" ] \
            || warn "claude binary not executable: $CLAUDE_PATH — run \`bsec user add $AGENT_USER\` (shared binary install) or set claude_path"
        for f in /usr/local/libexec/blue-agent/claude-sdk-runas \
                 /usr/local/libexec/blue-agent/claude-acp; do
            [ -x "$f" ] \
                || warn "claude spawn piece missing: $f — re-run \`bsec user add $AGENT_USER\`"
        done
        if [ -x /usr/local/libexec/blue-agent/claude-auth-check ] \
        && [ "$AGENT_USER" != "$(id -un)" ]; then
            if ! sudo -n -u "$AGENT_USER" \
                    /usr/local/libexec/blue-agent/claude-auth-check \
                    >/dev/null 2>&1; then
                warn "no claude auth for $AGENT_USER — dispatch will fail with agent_auth_missing until auth is configured"
            fi
        fi
        ;;
    *)
        warn "unknown AGENT_BACKEND '$AGENT_BACKEND' — skipping backend checks"
        ;;
esac

# -- tools ----------------------------------------------------------------------
# These run as the orchestrator — they verify the SHARED/system toolchain.
# Per-user toolchains (node via fnm, uv, playwright browsers) are the
# agent's own; the agent installs what it needs in-session.
for tool in git bash python3; do
    command -v "$tool" >/dev/null 2>&1 \
        || warn "$tool not on orchestrator PATH (may affect setup scripts)"
done

for t in ${EXTRA_TOOLS:-}; do
    command -v "$t" >/dev/null 2>&1 \
        || warn "requested tool '$t' not found on PATH"
done

# -- blue-utils git subcommands ---------------------------------------------------
# The git-branch-* tools are installed per agent user into
# ~/.local/bin by bsec/scripts/setup_home_agent.sh — it runs as root
# under `bsec user add` / `bsec user setup` and copies the
# blue-utils/scripts/git-* glob (same as scripts/install
# step_git_tools). The orchestrator can't `command -v` as the agent, so
# verify the install location directly; warn-only like EXTRA_TOOLS.
for tool in git-branch-commit git-branch-close; do
    if [ "${BLUE_AGENT_DOCKER:-}" = "1" ]; then
        command -v "$tool" >/dev/null 2>&1 \
            || warn "$tool missing on PATH (the image installs it into /usr/local/bin)"
    else
        [ -x "$AGENT_HOME/.local/bin/$tool" ] \
            || warn "$tool missing for $AGENT_USER (expected $AGENT_HOME/.local/bin/$tool — re-run \`bsec user setup $AGENT_USER\`)"
    fi
done

echo "setup_user[$AGENT_USER]: OK (home=$AGENT_HOME backend=$AGENT_BACKEND cli=${AGENT_CLI_PATH:-${DEVIN_PATH:-${CLAUDE_PATH:-}}})"
