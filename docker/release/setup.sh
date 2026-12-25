#!/usr/bin/env bash
# blue-setup — the release image's first-run setup. Interactive CLI
# (docker exec -it <container> blue-setup); every vendor auth path is
# CLI-native and every token lands in the SAME Port Keeper vault the
# director's /secrets endpoints and the Credentials UI use — one
# secrets path for the whole system. Idempotent: re-running refreshes
# only what you re-enter; blank answers keep the current value.
#
#   blue-setup                 interactive whiptail TUI (a TTY with
#                              whiptail installed) — falls back to the
#                              line checklist when whiptail is absent
#                              or stdin is no TTY
#   blue-setup --legacy        the line checklist (pre-TUI behavior)
#   blue-setup --dry-run       print every action, write nothing
#   blue-setup --only STEPS    comma list: admin,devin,claude,opencode,
#                              groq,github,tailscale,agent,sudo
#   blue-setup --check         read-only verify report — vault slots,
#                              gitserver ssh, tailscale, secretary
#                              agent, env services (exit 1 on a
#                              failed probe; unset secrets report
#                              only)
#
# The TUI is a persistent menu: each row shows the step's live state,
# picking a row drops out to a console moment running the same step_*
# the legacy checklist drives, and quitting prints a change summary,
# offers the queued service restarts and lists the access URLs.
# --only is an explicit step list — it runs the line pipeline in
# either mode. With no TTY a selection must arrive on stdin or via
# --only: an exhausted pipe aborts with guidance — interactive steps
# never run unprompted. --dry-run still walks every step (prints
# only).
#
# Vault slots (file-mode keeper — writes go straight to registry.yaml;
# the :3000 daemon hot-reloads it):
#   blue-director/shared/blue-agent          DEVIN_API_KEY,
#                                             ANTHROPIC_API_KEY,
#                                             CLAUDE_CODE_OAUTH_TOKEN,
#                                             OPENCODE_API_KEY —
#                                             the canonical mirror BOTH
#                                             sidecars export at boot
#   blue-director/<env>/blue-director        GROQ_API_KEY, GITHUB_TOKEN
#                                            (operator entry point:
#                                            GITHUB_TOKEN_DIRECTOR)
#   blue-director/<env>/blue-agent-secretary GH_TOKEN (secagent push id;
#                                            entry: GH_TOKEN_SECRETARY)
#   clients:<user>                            web-login credential
#
# The `sudo` step (optional, default off) grants the service account
# passwordless sudo inside the container. It only writes RELEASE_SUDO
# into the lane file — the root side applies/removes the validated
# /etc/sudoers.d/blue drop-in when this command exits and provisioning
# re-applies it on every boot, so the toggle survives `docker rm` but
# the unprivileged pass never touches /etc/sudoers.d.
set -euo pipefail

# Dev mode (BLUE_DEV_SOURCE=1 — `stack.sh dev`): re-exec the mounted
# twin so orchestration edits apply without an image rebuild.
if [ "${BLUE_DEV_SOURCE:-}" = 1 ]; then
  _dev="/opt/blue/docker/release/setup.sh"
  [ "$(readlink -f "${BASH_SOURCE[0]}")" = "$_dev" ] || exec bash "$_dev" "$@"
fi

SVC_USER="${BLUE_SVC_USER:-blue}"
SRC=/opt/blue
# Everything setup writes — vault slots, config edits, tailscale state —
# belongs to the service account; drop when invoked as root (`docker
# exec` defaults to root) so nothing lands root-owned. Root stays on as
# the parent only to reconcile the sudoers drop-in afterwards: the
# `sudo` step persists RELEASE_SUDO in the lane file from the
# unprivileged pass and this wrapper applies/removes the validated
# drop-in before exiting — immediate apply without giving the service
# account any path to root. Skipped for --check/--dry-run (read-only).
if [ "$(id -u)" = 0 ]; then
  _svc_home="$(getent passwd "$SVC_USER" | cut -d: -f6)"
  _reconcile=1
  for _a in "$@"; do
    case "$_a" in --check|--dry-run) _reconcile=0 ;; esac
  done
  setpriv --reuid "$SVC_USER" --regid "$SVC_USER" --init-groups \
    env HOME="$_svc_home" USER="$SVC_USER" LOGNAME="$SVC_USER" \
    PATH="$_svc_home/.local/bin:/usr/local/bin:$PATH" "$0" "$@"
  _rc=$?
  if [ "$_reconcile" = 1 ]; then
    bash "$SRC/docker/release/sudo-apply.sh" \
      || echo "blue-setup: sudoers reconcile failed" >&2
  fi
  exit "$_rc"
fi
# `docker exec -u <user>` doesn't set HOME/USER — derive them so the
# script behaves the same however it was entered.
if [ "$(id -u)" != 0 ] && [ -z "${HOME:-}" ]; then
  export HOME="$(getent passwd "$(id -u)" | cut -d: -f6)" \
         USER="${USER:-$(id -un)}" LOGNAME="${LOGNAME:-$(id -un)}"
fi

export PATH="$HOME/.local/bin:/usr/local/bin:$PATH"
CONF="$HOME/.config/blue-director"
ENV_NAME="${BLUE_ENV:-prod}"
LANE_FILE=""
for f in "$CONF/release.env" "$CONF/docker-single.env"; do
  [ ! -f "$f" ] || { LANE_FILE="$f"; . "$f"; }
done
ENV_NAME="${RELEASE_ENV:-${DOCKER_SINGLE_ENV:-$ENV_NAME}}"
GROUP=blue-director
DRY=0
ONLY=""
CHECK=0
LEGACY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1 ;;
    --check)   CHECK=1 ;;
    --legacy)  LEGACY=1 ;;
    --only)    ONLY="${2:?--only needs a step list}"; shift ;;
    -h|--help) sed -n '2,45p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option '$1'" >&2; exit 1 ;;
  esac
  shift
done

# TUI — the default front end: a persistent whiptail menu over the
# same step_* functions the legacy checklist walks. It engages only
# for a bare interactive run: --legacy pins the checklist, --only is
# an explicit step list (line pipeline in either mode), --check is
# read-only, and a missing whiptail or a non-TTY stdin falls back so
# pipes/`--only`/the e2e mock keep working unchanged. Steps run in a
# console moment (the menu is a whiptail process that exits before the
# step runs), so their reads/prompts need no porting — TUI mode only
# changes how restarts are offered (queued to the exit summary instead
# of inline prompts) and adds the tailnet hostname input.
TUI=0
if [ "$LEGACY" = 0 ] && [ -z "$ONLY" ] && [ "$CHECK" = 0 ] \
   && [ -t 0 ] && command -v whiptail >/dev/null 2>&1; then
  TUI=1
fi
RESULT=""            # a step's one-line outcome — recorded in CHANGES
STEP_RAN=""          # space-separated keys that ran this session
CHANGES=""           # newline-joined "<key>: <result>" exit summary
RESTART_WINDOWS=""   # space-separated launcher window ids to restart
RESTART_REASONS=""   # newline-joined "windows — why" exit-summary rows

# mark_ran/add_change — session bookkeeping the exit summary renders.
mark_ran()   { case " $STEP_RAN " in *" $1 "*) ;; *) STEP_RAN="$STEP_RAN $1" ;; esac; }
add_change() { CHANGES="${CHANGES:+$CHANGES
}$1: $2"; }

# need_restart WINDOWS REASON — queue service restarts for the exit
# summary (the TUI batches them into one warned blue-launch -r instead
# of the steps' inline offers; WINDOWS is a csv like "web,dr,vo").
need_restart() {
  local w
  for w in ${1//,/ }; do
    case " $RESTART_WINDOWS " in
      *" $w "*) ;; *) RESTART_WINDOWS="$RESTART_WINDOWS $w" ;;
    esac
  done
  RESTART_REASONS="${RESTART_REASONS:+$RESTART_REASONS
}$1 — $2"
}

# ---------------------------------------------------------------------
# Agent registry — each ACP-compatible agent CLI is one "key|bin|label"
# entry plus a step_<key>() function that runs the vendor's own auth
# flow and vault_writes the resulting token(s) onto the blue-agent
# role. To add an agent (e.g. a future Codex CLI): append an entry,
# write its step, and it shows up in the menu automatically.
AGENTS=(
  "devin|devin|Devin CLI (devin auth login --force-manual-token-flow)"
  "claude|claude|Claude Code (claude setup-token)"
  "opencode|opencode|OpenCode (opencode auth login / OPENCODE_API_KEY)"
)
MENU_KEYS=(admin)
for _a in "${AGENTS[@]}"; do MENU_KEYS+=("${_a%%|*}"); done
MENU_KEYS+=(groq github tailscale agent sudo)

want() { [ -z "$ONLY" ] || [[ ",$ONLY," == *",$1,"* ]]; }
say()  { echo ">> $*"; }
note() { echo "   $*"; }

# vault_id ID — role shorthand → full keeper identity. `shared/<role>`
# resolves into the group shared mirror; a bare role into the env; a
# full g/e/r passes through.
vault_id() {
  case "$1" in
    shared/*) echo "$GROUP/$1" ;;
    */*)      echo "$1" ;;
    *)        echo "$GROUP/$ENV_NAME/$1" ;;
  esac
}

# vault_write ID NAME — read a secret from stdin into the keeper.
vault_write() {
  local id name
  id="$(vault_id "$1")"; name="$2"
  if [ "$DRY" = 1 ]; then
    say "dry-run: port-keeper secret set $id $name"
    cat >/dev/null
    return 0
  fi
  port-keeper secret set "$id" "$name"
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

is_set() { port-keeper secret get "$(vault_id "$1")" "$2" >/dev/null 2>&1; }

# lane_set KEY=VAL — upsert a setup-managed key in the lane file
# (release.env, or docker-single.env on the multi lane — the same file
# the header block sources). Provision's lane-env rewrite carries
# non-managed keys over, so the value survives every boot.
lane_set() {
  if [ -z "$LANE_FILE" ]; then
    LANE_FILE="$CONF/release.env"
    mkdir -p "$CONF"; touch "$LANE_FILE"
  fi
  if grep -q "^${1%%=*}=" "$LANE_FILE"; then
    sed -i "s|^${1%%=*}=.*|$1|" "$LANE_FILE"
  else
    echo "$1" >> "$LANE_FILE"
  fi
}

AGENT_CFG="$CONF/$ENV_NAME.agent_config.yaml"

# secretary_agent — current agent.secretary.agent value (bare word,
# empty when the config is absent — a missing file must not trip
# pipefail + set -e in dry-run/check passes).
secretary_agent() {
  grep -m1 -A6 '^  secretary:' "$AGENT_CFG" 2>/dev/null \
    | grep -m1 -oE 'agent:[[:space:]]*[A-Za-z_-]+' | cut -d: -f2- \
    | tr -d ' ' || true
}

# set_secretary_agent NAME — surgical line-edit of
# agent.secretary.agent, comments preserved (the director's config
# watcher hot-reloads it for new conversations).
set_secretary_agent() {
  /opt/blue/.venv/bin/python - "$AGENT_CFG" "$1" <<'PY'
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

# offer_sidecar_restart — a freshly enrolled vault credential only
# reaches the ACP backends after the sidecars re-export it at boot.
# TUI mode queues the bounce for the exit summary's warned batch
# instead of prompting mid-step.
offer_sidecar_restart() {
  if [ "$DRY" = 1 ]; then
    say "dry-run: blue-launch -r sec,wk"
    return 0
  fi
  if [ "$TUI" = 1 ]; then
    need_restart "sec,wk" "sidecars export vault creds at boot"
    note "sidecar restart queued — offered once at exit"
    return 0
  fi
  if [ -t 0 ]; then
    local yn=""
    read -rp "   restart the agent sidecars to load it? [Y/n]: " yn || true
    case "$yn" in
      n|N) note "skipped — run 'blue-launch -r sec,wk' when ready"; return 0 ;;
    esac
    if blue-launch -r sec,wk >/dev/null 2>&1; then
      note "sidecars restarted — credential live"
    else
      note "restart failed — run 'blue-launch -r sec,wk' by hand"
    fi
  else
    note "run 'blue-launch -r sec,wk' — sidecars export vault creds at boot"
  fi
}

# offer_agent_apply AGENT — after step_<agent> enrolls a credential:
# when the secretary still sits on the seeded `echo`, offer to switch it
# to the enrolled agent (an explicit non-echo choice is never
# clobbered); then offer the sidecar restart that loads the credential.
offer_agent_apply() {
  local agent="$1" cur yn=""
  cur="$(secretary_agent)"
  if [ "$cur" = "echo" ]; then
    if [ "$DRY" = 1 ]; then
      say "dry-run: offer agent.secretary.agent=$agent"
    elif [ -t 0 ]; then
      read -rp "   apply $agent as the secretary agent (currently echo)? [Y/n]: " yn || true
      case "$yn" in
        n|N) note "kept echo — 'blue-setup --only agent' switches later" ;;
        *)   set_secretary_agent "$agent" ;;
      esac
    else
      note "secretary still answers as 'echo' — 'blue-setup --only agent' switches it"
    fi
  elif [ "$cur" != "$agent" ]; then
    note "secretary agent is '$cur' — kept (explicit choice); the"
    note "credential is still enrolled for worker dispatches"
  fi
  offer_sidecar_restart
}

menu_label() {
  case "$1" in
    admin)     echo "admin web login (port-keeper client)" ;;
    groq)      echo "Groq STT key (GROQ_API_KEY)" ;;
    github)    echo "GitHub push tokens (GITHUB_TOKEN_DIRECTOR / GH_TOKEN_SECRETARY)" ;;
    tailscale) echo "Tailscale — join tailnet + publish stack (optional)" ;;
    agent)     echo "secretary agent switch (agent.secretary.agent)" ;;
    sudo)      echo "container: passwordless sudo for '$SVC_USER' (advanced — off by default)" ;;
    *)
      local a k b l
      for a in "${AGENTS[@]}"; do
        IFS='|' read -r k b l <<< "$a"
        if [ "$k" = "$1" ]; then
          if command -v "$b" >/dev/null 2>&1; then
            echo "agent: $l"
          else
            echo "agent: $l — $b not installed (token paste only)"
          fi
          return 0
        fi
      done
      echo "$1" ;;
  esac
}

# menu_pick — interactive checklist over MENU_KEYS. A TTY with a blank
# answer keeps the minimum (admin only). A non-TTY stdin must carry a
# selection: an empty/EOF read (the `curl | bash` install shape) aborts
# with guidance — never auto-run interactive steps unprompted (an
# exhausted pipe used to select every step and 'tailscale up' blocked
# on auth — the real-install hang). --dry-run still walks all steps
# non-interactively: it only prints.
menu_pick() {
  local i key
  echo "== setup checklist ==" >&2
  for i in "${!MENU_KEYS[@]}"; do
    printf "  %d) %s\n" "$((i + 1))" "$(menu_label "${MENU_KEYS[$i]}")" >&2
  done
  local sel=""
  read -rp "select steps (csv numbers or names, all, none) [1]: " sel || true
  if [ ! -t 0 ] && [ -z "$sel" ]; then
    if [ "$DRY" = 1 ]; then
      ONLY="$(IFS=,; echo "${MENU_KEYS[*]}")"
      return 0
    fi
    cat >&2 <<'EOF'
blue-setup: stdin is not a terminal and carried no selection — aborting.
Run it interactively from a terminal:
  blue setup                                  (host manager)
  docker exec -it <container> blue-setup      (direct)
Or drive it non-interactively:
  blue setup --only admin,groq
  printf 'admin\n' | blue setup
EOF
    exit 1
  fi
  sel="${sel:-1}"
  local norm
  norm="$(printf '%s' "$sel" | tr 'A-Z ' 'a-z,')"
  case "$norm" in
    all|a)
      ONLY="$(IFS=,; echo "${MENU_KEYS[*]}")" ;;
    none|n)
      ONLY="none" ;;
    *)
      ONLY=""
      local -a parts
      IFS=',' read -ra parts <<< "$norm"
      local p ok
      for p in "${parts[@]}"; do
        [ -n "$p" ] || continue
        if [[ "$p" =~ ^[0-9]+$ ]]; then
          if [ "$p" -lt 1 ] || [ "$p" -gt "${#MENU_KEYS[@]}" ]; then
            echo "bad selection '$p'" >&2; exit 1
          fi
          p="${MENU_KEYS[$((p - 1))]}"
        fi
        ok=0
        for key in "${MENU_KEYS[@]}"; do [ "$p" = "$key" ] && ok=1; done
        [ "$ok" = 1 ] || { echo "unknown step '$p'" >&2; exit 1; }
        ONLY="${ONLY:+$ONLY,}$p"
      done
      [ -n "$ONLY" ] || { echo "nothing selected" >&2; exit 1; } ;;
  esac
}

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
  RESULT="web login '$user' password set"
}

# devin_harvest_key — pull the API token `devin auth login` stored in
# credentials.toml (the `windsurf_api_key` entry; same minimal TOML scan
# devin-acp uses). Prints the token on stdout, empty on failure.
devin_harvest_key() {
  local f="${DEVIN_CREDENTIALS:-$HOME/.local/share/devin/credentials.toml}"
  [ -f "$f" ] || return 0
  sed -n 's/^[[:space:]]*windsurf_api_key[[:space:]]*=[[:space:]]*//p' "$f" \
    | head -1 | tr -d "\"' \t"
}

step_devin() {
  say "devin — 'devin auth login --force-manual-token-flow' or DEVIN_API_KEY"
  note "the headless login prints an auth URL — authorize it in any"
  note "browser and paste the code back; the stored token is then"
  note "harvested into the vault. The ACP backend reads DEVIN_API_KEY"
  note "from the vault (the CLI's own credentials file is container-"
  note "local and not used by spawned sessions)."
  is_set shared/blue-agent DEVIN_API_KEY && note "currently set — blank keeps it"
  if [ "$DRY" = 1 ]; then
    say "dry-run: devin auth login --force-manual-token-flow"
    say "dry-run: harvest $HOME/.local/share/devin/credentials.toml → DEVIN_API_KEY"
  elif [ -t 0 ] && command -v devin >/dev/null 2>&1; then
    local yn=""
    read -rp "   run guided 'devin auth login' now? [y/N]: " yn || true
    case "$yn" in
      y|Y)
        if devin auth login --force-manual-token-flow; then
          local harvested=""
          harvested="$(devin_harvest_key)"
          if [ -n "$harvested" ]; then
            printf '%s' "$harvested" | vault_write shared/blue-agent DEVIN_API_KEY
            note "login token harvested → vault DEVIN_API_KEY"
            RESULT="DEVIN_API_KEY enrolled"
            offer_agent_apply devin
            return 0
          fi
          note "no token in credentials.toml — paste one below"
        else
          note "devin auth login failed — paste a token below instead"
        fi ;;
    esac
  fi
  local k=""
  prompt_secret k "   DEVIN_API_KEY"
  [ -n "$k" ] || { note "skipped"; return 0; }
  printf '%s' "$k" | vault_write shared/blue-agent DEVIN_API_KEY
  RESULT="DEVIN_API_KEY enrolled"
  offer_agent_apply devin
}

step_claude() {
  say "claude — 'claude setup-token' (supported headless auth) or ANTHROPIC_API_KEY"
  if [ "$DRY" = 1 ]; then
    say "dry-run: claude setup-token"
  elif [ -t 0 ] && command -v claude >/dev/null 2>&1; then
    local yn=""
    read -rp "   run 'claude setup-token' now? [y/N]: " yn || true
    case "$yn" in
      y|Y)
        claude setup-token || note "setup-token failed — paste a token below instead"
        ;;
    esac
  fi
  note "if setup-token printed an OAuth token, paste it (or an API key)"
  is_set shared/blue-agent CLAUDE_CODE_OAUTH_TOKEN && note "oauth token currently set"
  is_set shared/blue-agent ANTHROPIC_API_KEY && note "api key currently set"
  local k="" which=""
  read -rp "   token type [oauth/api]: " which || true
  prompt_secret k "   token value (blank = skip)"
  [ -n "$k" ] || { note "skipped"; return 0; }
  case "$which" in
    api|API|anthropic)
      printf '%s' "$k" | vault_write shared/blue-agent ANTHROPIC_API_KEY
      RESULT="ANTHROPIC_API_KEY enrolled" ;;
    *)
      printf '%s' "$k" | vault_write shared/blue-agent CLAUDE_CODE_OAUTH_TOKEN
      RESULT="oauth token enrolled" ;;
  esac
  offer_agent_apply claude
}

step_opencode() {
  say "opencode — 'opencode auth login' (guided, any provider) or OPENCODE_API_KEY"
  note "auth login is interactive per provider (OpenRouter etc.) and"
  note "stores credentials in opencode's own store under"
  note "~/.local/share/opencode/ (opencode.db credential rows on 2.6.x)"
  note "for the '$SVC_USER' account the sessions run as — nothing"
  note "travels the vault for that path. OPENCODE_API_KEY is OpenCode's"
  note "hosted zen key; it reaches spawned sessions through the"
  note "OPENCODE_* session-env allowlist. Provider-free models work"
  note "with neither — auth stays optional."
  is_set shared/blue-agent OPENCODE_API_KEY && note "zen key currently set — blank keeps it"
  if [ "$DRY" = 1 ]; then
    say "dry-run: opencode auth login"
    say "dry-run: prompt OPENCODE_API_KEY → shared/blue-agent vault"
  elif [ -t 0 ] && command -v opencode >/dev/null 2>&1; then
    local yn=""
    read -rp "   run 'opencode auth login' now? [y/N]: " yn || true
    case "$yn" in
      y|Y)
        opencode auth login \
          || note "auth login failed — paste a zen key below instead"
        ;;
    esac
  fi
  local k=""
  prompt_secret k "   OPENCODE_API_KEY (blank = skip)"
  if [ -n "$k" ]; then
    printf '%s' "$k" | vault_write shared/blue-agent OPENCODE_API_KEY
    RESULT="OPENCODE_API_KEY enrolled"
  fi
  offer_agent_apply opencode
}

step_groq() {
  say "groq — GROQ_API_KEY (speech-to-text for uploaded takes)"
  is_set blue-director GROQ_API_KEY && note "currently set — blank keeps it"
  local k=""
  prompt_secret k "   GROQ_API_KEY"
  [ -n "$k" ] || { note "skipped"; return 0; }
  printf '%s' "$k" | vault_write blue-director GROQ_API_KEY
  RESULT="GROQ_API_KEY set"
}

step_github() {
  # Destination-scoped entry-point names — they map onto the unchanged
  # keeper slots GITHUB_TOKEN (director) and GH_TOKEN (secagent).
  say "github — optional push/mirror identities"
  note "GITHUB_TOKEN_DIRECTOR → director role (project_create remote minting)"
  note "GH_TOKEN_SECRETARY → secagent role (the secretary's own pushes"
  note "only; workers never see it)"
  local k="" wrote=""
  is_set blue-director GITHUB_TOKEN && note "GITHUB_TOKEN_DIRECTOR currently set"
  prompt_secret k "   GITHUB_TOKEN_DIRECTOR (blank = skip)"
  if [ -n "$k" ]; then
    printf '%s' "$k" | vault_write blue-director GITHUB_TOKEN
    wrote="director"
  fi
  k=""
  is_set blue-agent-secretary GH_TOKEN && note "GH_TOKEN_SECRETARY currently set"
  prompt_secret k "   GH_TOKEN_SECRETARY (blank = skip)"
  if [ -n "$k" ]; then
    printf '%s' "$k" | vault_write blue-agent-secretary GH_TOKEN
    wrote="${wrote:+$wrote + }secretary"
  fi
  [ -n "$wrote" ] && RESULT="push token(s) set: $wrote"
  return 0
}

step_tailscale() {
  say "tailscale — join the tailnet + publish the stack via Tailscale Serve"
  note "optional — only needed to reach Blue Director from outside this"
  note "machine. tailscaled runs in userspace-networking mode, so no"
  note "/dev/net/tun device or NET_ADMIN cap is required on docker run."
  if ! command -v tailscale >/dev/null 2>&1; then
    note "tailscale not installed in this image — skipped"; return 0
  fi
  if ! pgrep -x tailscaled >/dev/null 2>&1; then
    note "tailscaled not running (entrypoint starts it) — skipped"
    return 0
  fi
  if tailscale status >/dev/null 2>&1; then
    # Joined: the machine name is read-only here — renaming a joined
    # node is `tailscale set --hostname`, not a join-time flag.
    note "already logged in: $(tailscale status --self --peers=false 2>/dev/null | head -1)"
    [ "$TUI" = 1 ] && \
      note "rename a joined node with 'tailscale set --hostname'" || true
  else
    local up_args=()
    if [ "$TUI" = 1 ]; then
      # The tailnet machine name is join-time only — ask once (the
      # input keeps "blue-director" as its editable default; the name
      # must be unique in the tailnet).
      local ts_name
      ts_name="$(whiptail --title "blue-setup — tailscale" \
        --inputbox "Name this node on the tailnet:" \
        10 60 "blue-director" 3>&1 1>&2 2>&3)" \
        || { note "cancelled"; return 0; }
      up_args+=(--hostname="${ts_name:-blue-director}")
    fi
    note "running 'tailscale up' — open the printed auth URL in a browser"
    note "(or pass an auth key: tailscale up --auth-key=tskey-...)"
    if [ "$DRY" = 1 ]; then
      say "dry-run: tailscale up ${up_args[*]}"
    else
      # ${arr[@]+...}: bash 3.2 under `set -u` errors on "${arr[@]}"
      # when the array is empty — the + guard expands to nothing.
      tailscale up ${up_args[@]+"${up_args[@]}"} \
        || note "tailscale up failed"
    fi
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
  lane_set "RELEASE_TS_PORT=$ts_port"
  blue-launch -s tail --ts-port "$ts_port" || true
  RESULT="tailnet published on :$ts_port"
  # The Host/Origin allow-lists bake at window build — bounce the
  # client (vite's Host check on the --preview fallback lane; Caddy
  # does no Host check) plus the OriginGate-gated director + voice so
  # they pick up the just-published tailnet name now (the launcher
  # derives it live from tailscaled; lane_set above gives this run
  # --ts-port). The watchdog's `-s` probe converges on the same rebuilt
  # command — a no-op for running services — so it doesn't fight the
  # restarts. TUI mode queues the bounce for the exit summary's warned
  # batch; legacy restarts inline.
  if [ "$TUI" = 1 ]; then
    need_restart "web,dr,vo" "Host/Origin allow-lists pick up the tailnet name"
    note "published — the allow-list restart is queued for exit"
  else
    blue-launch -r web,dr,vo >/dev/null 2>&1 || true
    note "published — 'blue-launch -S tail' shows the tailnet URL"
  fi
}

step_agent() {
  say "agent — which backend drives the secretary's own sessions"
  local cur="" pick="" opts="echo" a k
  for a in "${AGENTS[@]}"; do k="${a%%|*}"; opts="$opts | $k"; done
  cur="$(secretary_agent)"
  note "current: ${cur:-unknown} ($opts)"
  read -rp "   secretary agent [keep]: " pick || true
  case "$pick" in
    echo) ;;
    "")
      note "kept"; return 0 ;;
    *)
      local ok=0
      for a in "${AGENTS[@]}"; do [ "$pick" = "${a%%|*}" ] && ok=1; done
      [ "$ok" = 1 ] || { note "kept"; return 0; } ;;
  esac
  if [ "$DRY" = 1 ]; then
    say "dry-run: set agent.secretary.agent=$pick in $AGENT_CFG"
    return 0
  fi
  set_secretary_agent "$pick"
  RESULT="secretary agent → $pick"
  # A real agent needs its credential exported at sidecar boot — offer
  # the bounce (echo needs nothing).
  [ "$pick" = "echo" ] || offer_sidecar_restart
}

step_sudo() {
  say "sudo — optional passwordless sudo for the '$SVC_USER' account"
  note "OFF by default: sessions and services can't elevate inside the"
  note "container. Enable only if your projects need apt/build-level"
  note "root — anything running as '$SVC_USER' (agent sessions"
  note "included) then holds full root."
  local cur=off pick=""
  [ -f /etc/sudoers.d/blue ] && cur=on
  note "current: $cur (persisted: ${RELEASE_SUDO:-off})"
  read -rp "   allow '$SVC_USER' passwordless sudo? [on/off/keep]: " pick || true
  case "$(printf '%s' "$pick" | tr 'A-Z' 'a-z')" in
    on)  pick=on ;;
    off) pick=off ;;
    *)   note "kept ($cur)"; return 0 ;;
  esac
  if [ "$DRY" = 1 ]; then
    say "dry-run: RELEASE_SUDO=$pick in the lane file + sudoers drop-in $pick"
    return 0
  fi
  lane_set "RELEASE_SUDO=$pick"
  RESULT="passwordless sudo $pick"
  # The reconcile itself needs root — this unprivileged pass can't
  # touch /etc/sudoers.d. When sudo is already enabled `sudo -n`
  # applies the change inline; otherwise the invoking root wrapper
  # applies on exit (`docker exec` runs setup as root) and provision
  # re-applies from the lane file on every boot.
  if sudo -n bash "$SRC/docker/release/sudo-apply.sh" >/dev/null 2>&1; then
    note "applied — passwordless sudo $pick"
  else
    note "persisted — applies when this setup run exits (root"
    note "reconcile) or at next container start; a bare service-"
    note "account invocation can force it now via a root exec:"
    note "  docker exec -u root <container> blue-sudo-apply"
  fi
}

# ---------------------------------------------------------------------
# --check — read-only verify report over every setup surface. Secrets
# report set/unset only (a zero-credential baseline is valid); the
# gitserver ssh handshake and the env-services probe are the failing
# checks — exit 1 when one is down.
check_row() { printf '  %-42s %s\n' "$1" "$2"; }
slot_state() { is_set "$1" "$2" && echo set || echo unset; }

cmd_check() {
  local rc=0
  echo "blue-setup --check — env '$ENV_NAME' (read-only)"

  local clients
  clients="$(port-keeper client list 2>/dev/null \
    | grep -vc '^no clients$' || true)"
  check_row "admin web-login clients" "${clients:-0} enrolled"
  check_row "shared/blue-agent: DEVIN / ANTHROPIC / CLAUDE_OAUTH / OPENCODE" \
    "$(slot_state shared/blue-agent DEVIN_API_KEY) / \
$(slot_state shared/blue-agent ANTHROPIC_API_KEY) / \
$(slot_state shared/blue-agent CLAUDE_CODE_OAUTH_TOKEN) / \
$(slot_state shared/blue-agent OPENCODE_API_KEY)"
  check_row "env/blue-director: GROQ / GITHUB_TOKEN_DIRECTOR" \
    "$(slot_state blue-director GROQ_API_KEY) / \
$(slot_state blue-director GITHUB_TOKEN)"
  check_row "env/blue-agent-secretary: GH_TOKEN_SECRETARY" \
    "$(slot_state blue-agent-secretary GH_TOKEN)"
  check_row "secretary agent (agent.secretary.agent)" \
    "$(secretary_agent)"
  local _sudo_state=disabled
  [ -f /etc/sudoers.d/blue ] && _sudo_state=enabled
  check_row "passwordless sudo ($SVC_USER)" \
    "$_sudo_state (persisted: ${RELEASE_SUDO:-off})"

  local git_port="${RELEASE_GIT_PORT:-${DOCKER_SINGLE_GIT_PORT:-${BLUE_GIT_PORT:-8011}}}"
  case "${RELEASE_GIT:-${DOCKER_SINGLE_GIT:-${BLUE_GIT:-gitserver}}}" in
    gitserver)
      # Full handshake — the banner probe only proves sshd listens;
      # ls-remote exercises the enrolled client key + git-serve.
      if timeout 15 git ls-remote \
          "ssh://git@127.0.0.1:$git_port/secretary-home.git" HEAD \
          >/dev/null 2>&1; then
        check_row "gitserver ssh (:$git_port)" \
          "ok — ls-remote secretary-home.git"
      else
        check_row "gitserver ssh (:$git_port)" \
          "FAIL — ssh handshake/ls-remote failed"
        rc=1
      fi ;;
    local) check_row "gitserver ssh" "n/a — git lane is 'local'" ;;
    *)     check_row "gitserver ssh" "n/a — unknown lane" ;;
  esac

  if ! command -v tailscale >/dev/null 2>&1; then
    check_row "tailscale" "not installed"
  elif ! pgrep -x tailscaled >/dev/null 2>&1; then
    check_row "tailscale" "tailscaled not running"
  elif tailscale status >/dev/null 2>&1; then
    check_row "tailscale" \
      "logged in — $(tailscale status --self --peers=false 2>/dev/null | awk 'NR==1{print $2}')"
  else
    check_row "tailscale" "not logged in"
  fi

  echo "  services (env + pkeeper):"
  blue-launch -S env || rc=1
  blue-launch -S pk || rc=1
  return "$rc"
}

# ---------------------------------------------------------------------
# TUI — the whiptail front end. A persistent menu mirrors MENU_KEYS
# with each row's live state (step_state); picking a row clears to a
# console moment and runs the same step_* function the legacy
# checklist uses. Steps that drive real CLIs (devin/claude auth,
# `tailscale up`) work unchanged — whiptail isn't running while the
# step owns the terminal.

# ts_self_name — the node's tailnet DNS name ("" before join).
ts_self_name() {
  tailscale status --self --peers=false 2>/dev/null \
    | awk 'NR==1 {print $2}' || true
}

# step_state KEY — the one-line live state the menu row shows (and the
# "per-step result" the plan wants: re-rendered after every run).
step_state() {
  case "$1" in
    admin)
      local n
      n="$(port-keeper client list 2>/dev/null \
        | grep -vc '^no clients$' || true)"
      echo "clients: ${n:-0}" ;;
    devin)
      is_set shared/blue-agent DEVIN_API_KEY \
        && echo "key set" || echo "unset" ;;
    claude)
      local s=""
      is_set shared/blue-agent CLAUDE_CODE_OAUTH_TOKEN && s="oauth"
      is_set shared/blue-agent ANTHROPIC_API_KEY \
        && s="${s:+$s + }api key"
      echo "${s:-unset}" ;;
    opencode)
      local s="" d="$HOME/.local/share/opencode"
      is_set shared/blue-agent OPENCODE_API_KEY && s="zen key"
      [ -s "$d/auth.json" ] && s="${s:+$s + }auth.json"
      if [ -f "$d/opencode.db" ] \
        && python3 -c "import sqlite3,sys; sys.exit(
          0 if sqlite3.connect('file:$d/opencode.db?mode=ro',
          uri=True).execute('select 1 from credential where active=1
          limit 1').fetchone() else 1)" 2>/dev/null; then
        s="${s:+$s + }db creds"
      fi
      echo "${s:-unset}" ;;
    groq)
      is_set blue-director GROQ_API_KEY \
        && echo "key set" || echo "unset" ;;
    github)
      local d=unset s=unset
      is_set blue-director GITHUB_TOKEN && d=set
      is_set blue-agent-secretary GH_TOKEN && s=set
      echo "director: $d, secretary: $s" ;;
    tailscale)
      if ! command -v tailscale >/dev/null 2>&1; then
        echo "not installed"
      elif ! pgrep -x tailscaled >/dev/null 2>&1; then
        echo "tailscaled down"
      elif ! tailscale status >/dev/null 2>&1; then
        echo "not logged in"
      elif tailscale serve status 2>/dev/null | grep -q '^https://'; then
        echo "published ($(ts_self_name))"
      else
        echo "logged in ($(ts_self_name)) — not published"
      fi ;;
    agent) echo "current: $(secretary_agent)" ;;
    sudo)
      [ -f /etc/sudoers.d/blue ] && echo "on" || echo "off" ;;
    *) echo "" ;;
  esac
}

# tui_menu — paint the main menu; prints the picked tag (empty/ESC =
# quit). check and quit are pseudo-entries outside MENU_KEYS.
tui_menu() {
  local items=() key st
  for key in "${MENU_KEYS[@]}"; do
    st="$(step_state "$key")"
    case " $STEP_RAN " in *" $key "*) st="$st · ran" ;; esac
    items+=("$key" "$(menu_label "$key")  [$st]")
  done
  items+=("check" "read-only verify report (the --check surface)")
  items+=("quit"  "finish — change summary, restarts, access URLs")
  whiptail --title "blue-setup — env '$ENV_NAME'" \
    --menu "Run a step; its [state] refreshes after each one." \
    24 78 16 "${items[@]}" 3>&1 1>&2 2>&3
}

# tui_console CMD — drop out of the menu to a clear console, run the
# command (the step's own prompts + any real CLI output work on the
# tty), then wait before repainting.
tui_console() {
  clear
  "$@"
  local rc=$?
  echo
  read -rp "   press Enter to return to the menu" _ || true
  return "$rc"
}

# tui_run KEY — one step in its console moment; records the session
# bookkeeping the exit summary renders.
tui_run() {
  local key="$1"
  RESULT=""
  if tui_console "step_$key"; then
    mark_ran "$key"
    [ -n "$RESULT" ] && add_change "$key" "$RESULT"
  else
    add_change "$key" "FAILED"
  fi
  return 0
}

# ts_url — the published tailnet URL ("" when not published): the
# serve-status block bound to the persisted lane port, or the node's
# Self.DNSName + that port when the mount predates this boot (the same
# derivation blauncher's ts_url/ts_client_host use).
ts_url() {
  local ts_port="${RELEASE_TS_PORT:-${DOCKER_SINGLE_TS_PORT:-}}"
  [ -n "$ts_port" ] || return 0
  command -v tailscale >/dev/null 2>&1 || return 0
  tailscale status >/dev/null 2>&1 || return 0
  local url
  url="$(tailscale serve status 2>/dev/null | awk -v p="$ts_port" '
    /^https:\/\// {
      h=$1; sub("^https://", "", h)
      n=split(h, a, ":"); hp=(n > 1 ? a[n] : "443")
      if (hp == p) { print $1; exit }
    }')"
  if [ -z "$url" ]; then
    local dns
    dns="$(tailscale status --json 2>/dev/null \
      | sed -n 's/.*"DNSName":[[:space:]]*"\([^"]*\)".*/\1/p' | head -1)"
    [ -n "$dns" ] && url="https://${dns%.}:$ts_port"
  fi
  printf '%s' "$url"
}

# print_urls — the final access URLs: the local publish
# (BLUE_SETUP_CLIENT_PORT is the host publish port the `blue`/`stack.sh`
# managers inject on the exec; a bare `docker exec` falls back to the
# container port) plus the tailnet URL when the stack is published.
print_urls() {
  echo
  echo "  access URLs:"
  echo "    local    : http://localhost:${BLUE_SETUP_CLIENT_PORT:-5177}/"
  local url
  url="$(ts_url)"
  [ -n "$url" ] && echo "    tailnet  : $url"
  return 0
}

# tui_finish — the exit screen: what changed this run, which service
# windows restart because of it (warned, then one blue-launch -r), and
# the access URLs.
tui_finish() {
  clear
  echo "== blue-setup — run summary =="
  if [ -n "$CHANGES" ]; then
    echo "  changes this run:"
    printf '%s\n' "$CHANGES" | sed 's/^/    - /'
  else
    echo "  nothing changed this run"
  fi
  if [ -n "$RESTART_WINDOWS" ]; then
    echo
    echo "  service restarts queued by those changes:"
    printf '%s\n' "$RESTART_REASONS" | sed 's/^/    - /'
    local csv yn=""
    csv="$(printf '%s\n' $RESTART_WINDOWS | sort -u | paste -sd, -)"
    read -rp "  restart them now (blue-launch -r $csv)? [Y/n]: " yn || true
    case "$yn" in
      n|N)
        note "skipped — run 'blue-launch -r $csv' when ready" ;;
      *)
        if [ "$DRY" = 1 ]; then
          say "dry-run: blue-launch -r $csv"
        elif blue-launch -r "$csv" >/dev/null 2>&1; then
          note "restarted $csv"
        else
          note "restart failed — 'blue-launch -r $csv' retries it"
        fi ;;
    esac
  fi
  print_urls
}

# tui_main — the menu loop; ESC/quit falls through to the summary.
tui_main() {
  local choice
  while :; do
    choice="$(tui_menu)" || break
    case "$choice" in
      ""|quit) break ;;
      check)   tui_console cmd_check || true ;;
      *)       tui_run "$choice" ;;
    esac
  done
  tui_finish
}

# ---------------------------------------------------------------------
echo "blue-setup — env '$ENV_NAME' (vault: $HOME/.config/port-keeper/registry.yaml)"
[ "$CHECK" = 1 ] && { cmd_check; exit $?; }
[ "$DRY" = 1 ] && echo "== dry run: nothing will be written =="
if [ "$TUI" = 1 ]; then
  tui_main
else
  [ -n "$ONLY" ] || menu_pick
  [ "$ONLY" = "none" ] && { echo ">> nothing selected — done"; exit 0; }
  for key in "${MENU_KEYS[@]}"; do
    want "$key" && "step_$key"
  done
  echo ">> done — changes to secrets take effect on the next request; the"
  echo "   secretary agent switch is hot-reloaded for new conversations"
fi
