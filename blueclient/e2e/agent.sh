#!/usr/bin/env bash
# E2E agent stack — secagent sidecar (blue-agent serve, deterministic
# echo ACP agent) + secretary agent server over a throwaway home.
# Playwright webServer entry: E2E_HOME + E2E_AGENT_PORT +
# E2E_SECAGENT_PORT are exported by playwright.config.ts. `exec` so
# Playwright's SIGTERM reaches uvicorn directly.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
: "${E2E_HOME:?}" "${E2E_AGENT_PORT:?}" "${E2E_SECAGENT_PORT:?}"
# Wipe here, not in globalSetup: Playwright boots webServer BEFORE
# globalSetup, so a wipe there would delete the boot conversation's
# file under the running server (the next "new" would reuse #001).
rm -rf "$E2E_HOME"
mkdir -p "$E2E_HOME"

# Secretary config — point at the sidecar and run conversations on
# the echo ACP agent (verbatim replies, `!sleep N` for held turns).
# runner.projects_paths gives the stack a real two-project registry
# (proj1/proj2 as empty dirs) so organize/set-plan-project validation
# has something to check names against.
mkdir -p "$E2E_HOME/.config/blue-director" \
  "$E2E_HOME/projects/proj1" "$E2E_HOME/projects/proj2" \
  "$E2E_HOME/docs/plans"
# Mention-picker fixtures: real files under the seeded projects +
# one unscoped plan draft so the `#plans` pseudo-project lists.
printf 'def main():\n    print("hello")\n' > "$E2E_HOME/projects/proj1/src_main.py"
mkdir -p "$E2E_HOME/projects/proj1/src"
printf 'def helper():\n    return 42\n' > "$E2E_HOME/projects/proj1/src/util.py"
printf '# proj1\n' > "$E2E_HOME/projects/proj1/README.md"
printf '# notes\n' > "$E2E_HOME/projects/proj2/notes.md"
printf '# seed plan\n\n- [ ] a task\n' > "$E2E_HOME/docs/plans/seed-plan.md"
cat > "$E2E_HOME/.config/blue-director/agent_config.yaml" <<YAML
agent:
  secretary:
    agent: echo
    url: http://127.0.0.1:${E2E_SECAGENT_PORT}
    poll_s: 0.05
  runner:
    projects_paths:
      - "$E2E_HOME/projects"
YAML

# HOME redirects ~/.config/blue-director into the throwaway home —
# no user config leaks in, no test state leaks out. BLUE_REPO_*
# mirrors the launcher's version stamp (blauncher): frozen,
# deterministic, and immune to git safe.directory refusals under the
# redirected HOME.
export HOME="$E2E_HOME"
export PYTHONPATH="$ROOT"
export PATH="$ROOT/.venv/bin:$PATH"
export BLUE_REPO_SHA="0123456789abcdef0123456789abcdef01234567"
export BLUE_REPO_BRANCH="e2e-stack"
export BLUE_REPO_DATE="2026-01-02T03:04:05+00:00"
export BLUE_REPO_DIRTY="0"

# Secagent sidecar — journals + session index live under the
# throwaway home (BLUE_AGENT_STATE_DIR + per-cwd .blue_agent under
# BLUEDIRECTOR_HOME).
env \
  BLUE_AGENT_STATE_DIR="$E2E_HOME/blue-agent-state" \
  BLUE_PARENT_PID="$$" \
  "$ROOT/.venv/bin/python" -m blue_agent.cli serve \
    --port "$E2E_SECAGENT_PORT" --no-auth &
SECOND_PID=$!
trap 'kill "$SECOND_PID" 2>/dev/null || true' EXIT

# Wait for the sidecar before the director boots — its first turn
# must not race the sidecar's startup.
for _ in $(seq 1 100); do
  if curl -sf "http://127.0.0.1:${E2E_SECAGENT_PORT}/config" >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done

exec env \
  BLUEDIRECTOR_HOME="$E2E_HOME" \
  BLUEDIRECTOR_NO_AUTH="1" \
  BLUEBUTTON_SECAGENT_URL="http://127.0.0.1:${E2E_SECAGENT_PORT}" \
  "$ROOT/.venv/bin/python" -m bluedirector serve --port "$E2E_AGENT_PORT"
