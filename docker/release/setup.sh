#!/usr/bin/env bash
# blue-setup — the release image's first-run setup. Interactive CLI
# (docker exec -it <container> blue-setup); every vendor auth path is
# CLI-native and every token lands in the SAME Port Keeper vault the
# director's /secrets endpoints and the Credentials UI use — one
# secrets path for the whole system. Idempotent: re-running refreshes
# only what you re-enter; blank answers keep the current value.
#
#   blue-setup                 full interactive flow
#   blue-setup --dry-run       print every action, write nothing
#   blue-setup --only STEPS    comma list: admin,devin,claude,groq,
#                              github,tailscale,agent
#
# Vault slots (file-mode keeper — writes go straight to registry.yaml;
# the :3000 daemon hot-reloads it):
#   blue-secretary/<env>/blue-agent           DEVIN_API_KEY,
#                                             ANTHROPIC_API_KEY,
#                                             CLAUDE_CODE_OAUTH_TOKEN
#   blue-secretary/<env>/blue-director        GROQ_API_KEY, GITHUB_TOKEN
#   blue-secretary/<env>/blue-agent-secretary GH_TOKEN (secagent push id)
#   clients:<user>                            web-login credential
set -euo pipefail

export PATH="/root/.local/bin:/usr/local/bin:$PATH"
CONF=/root/.config/blue-secretary
ENV_NAME="${BLUE_ENV:-prod}"
LANE_FILE=""
for f in "$CONF/release.env" "$CONF/docker-single.env"; do
  [ ! -f "$f" ] || { LANE_FILE="$f"; . "$f"; }
done
ENV_NAME="${RELEASE_ENV:-${DOCKER_SINGLE_ENV:-$ENV_NAME}}"
GROUP=blue-secretary
DRY=0
ONLY=""

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --only)    ONLY="${2:?--only needs a step list}"; shift ;;
    -h|--help) sed -n '2,22p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option '$1'" >&2; exit 1 ;;
  esac
  shift
done

want() { [ -z "$ONLY" ] || [[ ",$ONLY," == *",$1,"* ]]; }
say()  { echo ">> $*"; }
note() { echo "   $*"; }

# vault_write ROLE NAME — read a secret from stdin into the keeper.
vault_write() {
  local role="$1" name="$2"
  if [ "$DRY" = 1 ]; then
    say "dry-run: port-keeper secret set $GROUP/$ENV_NAME/$role $name"
    cat >/dev/null
    return 0
  fi
  port-keeper secret set "$GROUP/$ENV_NAME/$role" "$name"
}

# prompt_secret VAR LABEL — hidden-echo read (falls back to a plain
# readline without a TTY so pipes still work).
prompt_secret() {
  local __var="$1" label="$2" v=""
  if [ -t 0 ]; then
    read -rsp "$label: " v; echo >&2
  else
    read -r v || true
  fi
  printf -v "$__var" '%s' "$v"
}

is_set() { port-keeper secret get "$GROUP/$ENV_NAME/$1" "$2" >/dev/null 2>&1; }

# ---------------------------------------------------------------------
step_admin() {
  say "admin — web-login user (verified by the keeper's /clients/verify)"
  local user pass
  read -rp "   username [admin]: " user || true
  user="${user:-admin}"
  prompt_secret pass "   password for '$user' (blank = keep/skip)"
  [ -n "$pass" ] || { note "skipped"; return 0; }
  if [ "$DRY" = 1 ]; then
    say "dry-run: port-keeper client hash $user | port-keeper client set $user"
    return 0
  fi
  printf '%s' "$pass" | port-keeper client hash "$user" \
    | port-keeper client set "$user"
  note "user '$user' enrolled — log in to the web client with it"
}

step_devin() {
  say "devin — DEVIN_API_KEY (Devin API key / service token)"
  note "the devin CLI is installed at /usr/local/bin/devin; the ACP"
  note "backend reads DEVIN_API_KEY from the vault (devin auth login"
  note "state is intentionally not used by spawned sessions)"
  is_set blue-agent DEVIN_API_KEY && note "currently set — blank keeps it"
  local k=""
  prompt_secret k "   DEVIN_API_KEY"
  [ -n "$k" ] || { note "skipped"; return 0; }
  printf '%s' "$k" | vault_write blue-agent DEVIN_API_KEY
}

step_claude() {
  say "claude — 'claude setup-token' (supported headless auth) or ANTHROPIC_API_KEY"
  if [ -t 0 ] && command -v claude >/dev/null 2>&1; then
    read -rp "   run 'claude setup-token' now? [y/N]: " yn || true
    case "$yn" in
      y|Y)
        claude setup-token || note "setup-token failed — paste a token below instead"
        ;;
    esac
  fi
  note "if setup-token printed an OAuth token, paste it (or an API key)"
  is_set blue-agent CLAUDE_CODE_OAUTH_TOKEN && note "oauth token currently set"
  is_set blue-agent ANTHROPIC_API_KEY && note "api key currently set"
  local k="" which=""
  read -rp "   token type [oauth/api]: " which || true
  prompt_secret k "   token value (blank = skip)"
  [ -n "$k" ] || { note "skipped"; return 0; }
  case "$which" in
    api|API|anthropic) printf '%s' "$k" | vault_write blue-agent ANTHROPIC_API_KEY ;;
    *)                 printf '%s' "$k" | vault_write blue-agent CLAUDE_CODE_OAUTH_TOKEN ;;
  esac
}

step_groq() {
  say "groq — GROQ_API_KEY (speech-to-text for uploaded takes)"
  is_set blue-director GROQ_API_KEY && note "currently set — blank keeps it"
  local k=""
  prompt_secret k "   GROQ_API_KEY"
  [ -n "$k" ] || { note "skipped"; return 0; }
  printf '%s' "$k" | vault_write blue-director GROQ_API_KEY
}

step_github() {
  say "github — optional push/mirror identities"
  note "GITHUB_TOKEN → director role (project_create remote minting)"
  note "GH_TOKEN → secagent role (the secretary's own pushes only;"
  note "workers never see it)"
  local k=""
  is_set blue-director GITHUB_TOKEN && note "GITHUB_TOKEN currently set"
  prompt_secret k "   GITHUB_TOKEN (blank = skip)"
  [ -z "$k" ] || printf '%s' "$k" | vault_write blue-director GITHUB_TOKEN
  k=""
  is_set blue-agent-secretary GH_TOKEN && note "GH_TOKEN currently set"
  prompt_secret k "   GH_TOKEN (blank = skip)"
  [ -z "$k" ] || printf '%s' "$k" | vault_write blue-agent-secretary GH_TOKEN
  return 0
}

step_tailscale() {
  say "tailscale — join the tailnet + publish the stack via Tailscale Serve"
  if ! command -v tailscale >/dev/null 2>&1; then
    note "tailscale not installed in this image — skipped"; return 0
  fi
  if ! pgrep -x tailscaled >/dev/null 2>&1; then
    note "tailscaled not running (entrypoint starts it) — skipped"
    return 0
  fi
  if tailscale status >/dev/null 2>&1; then
    note "already logged in: $(tailscale status --self --peers=false 2>/dev/null | head -1)"
  else
    note "running 'tailscale up' — open the printed auth URL in a browser"
    note "(or pass an auth key: tailscale up --auth-key=tskey-...)"
    if [ "$DRY" = 1 ]; then say "dry-run: tailscale up"; else tailscale up || note "tailscale up failed"; fi
  fi
  # Publish: the launcher mounts / (client) + /agent (director) +
  # /voice on the tailnet port; persist the port so boots re-publish.
  local ts_port="${RELEASE_TS_PORT:-${DOCKER_SINGLE_TS_PORT:-443}}"
  read -rp "   tailnet https port [$ts_port]: " ans || true
  ts_port="${ans:-$ts_port}"
  if [ "$DRY" = 1 ]; then
    say "dry-run: blauncher -e $ENV_NAME --ts-port $ts_port -s tail"
    return 0
  fi
  tailscale status >/dev/null 2>&1 || { note "not logged in — skipped"; return 0; }
  if [ -z "$LANE_FILE" ]; then
    LANE_FILE="$CONF/release.env"; touch "$LANE_FILE"
  fi
  if grep -q '^RELEASE_TS_PORT=' "$LANE_FILE"; then
    sed -i "s/^RELEASE_TS_PORT=.*/RELEASE_TS_PORT=$ts_port/" "$LANE_FILE"
  else
    echo "RELEASE_TS_PORT=$ts_port" >> "$LANE_FILE"
  fi
  blue-launch -s tail --ts-port "$ts_port" || true
  note "published — 'blue-launch -S tail' shows the tailnet URL"
}

step_agent() {
  say "agent — which backend drives the secretary's own sessions"
  local cfg="$CONF/$ENV_NAME.agent_config.yaml" cur="" pick=""
  cur="$(grep -m1 -A6 '^  secretary:' "$cfg" | grep -m1 'agent:' || true)"
  note "current: ${cur:-unknown} (echo | devin | claude)"
  read -rp "   secretary agent [keep]: " pick || true
  case "$pick" in
    devin|claude|echo) ;;
    *) note "kept"; return 0 ;;
  esac
  if [ "$DRY" = 1 ]; then
    say "dry-run: set agent.secretary.agent=$pick in $cfg"
    return 0
  fi
  /opt/blue/.venv/bin/python - "$cfg" "$pick" <<'PY'
import re, sys
path, want = sys.argv[1], sys.argv[2]
lines = open(path, encoding="utf-8").read().splitlines(keepends=True)
in_sec = False
for i, line in enumerate(lines):
    if re.match(r"^  secretary:", line):
        in_sec = True
        continue
    if in_sec and re.match(r"^  \S", line):
        break
    if in_sec and re.match(r"^    agent:", line):
        lines[i] = f"    agent: {want}\n"
        break
open(path, "w", encoding="utf-8").writelines(lines)
print(f"agent.secretary.agent = {want} (hot-reloaded — new conversations use it)")
PY
}

# ---------------------------------------------------------------------
echo "blue-setup — env '$ENV_NAME' (vault: /root/.config/port-keeper/registry.yaml)"
[ "$DRY" = 1 ] && echo "== dry run: nothing will be written =="
want admin     && step_admin
want devin     && step_devin
want claude    && step_claude
want groq      && step_groq
want github    && step_github
want tailscale && step_tailscale
want agent     && step_agent
echo ">> done — changes to secrets take effect on the next request; the"
echo "   secretary agent switch is hot-reloaded for new conversations"
