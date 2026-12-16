#!/usr/bin/env bash
# setup_secretary_dev.sh — one-time (idempotent) provisioning for
# running the 'dev' env of Blue Secretary as a non-orchestrator
# user, typically 'secretary'. See docs/operations/dev-as-secretary.md.
#
#   setup_secretary_dev.sh [--source REPO] [--clone DIR] [--home DIR]
#
# Defaults:
#   --source  /Users/myuser/projects/blue-secretary  (agents' checkout,
#             where dispatched agents commit — becomes 'origin')
#   --clone   ~/src/blue-secretary-dev                 (own checkout)
#   --home    ~/projects/dev                           (secretary home)
#
# Steps (each skipped when already done — rerun freely):
#   1. clone SOURCE → CLONE (safe.directory added for SOURCE)
#   2. uv sync in the clone (venv for bsec/bluedirector)
#   3. ~/.local/lib/screen_stack.sh, ~/.local/bin/{pkeeper,bdirector}
#      → symlinks into the clone (pkeeper = the stdlib HTTP client)
#   4. secretary home at HOME_DIR (home-skel + git init)
#   5. ~/.config/blue-secretary/dev.{config,agent_config}.yaml
#      (bsec init --env dev --single-user) + local.env stub (chmod 600)
#   6. ~/.config/port-keeper/port_keeper.yaml — server_url + a stub
#      master_key: slot for the scoped minter key (the keeper owner
#      mints blue-secretary/dev/launcher and hands over its key —
#      never the keeper's global master key)
set -euo pipefail

SOURCE="/Users/myuser/projects/blue-secretary"
CLONE="$HOME/src/blue-secretary-dev"
HOME_DIR="$HOME/projects/dev"
CONFIG_DIR="$HOME/.config/blue-secretary"

while [ $# -gt 0 ]; do
  case "$1" in
    --source) SOURCE="${2:?--source needs a path}"; shift ;;
    --clone)  CLONE="${2:?--clone needs a path}"; shift ;;
    --home)   HOME_DIR="${2:?--home needs a path}"; shift ;;
    -h|--help) sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 1 ;;
  esac
  shift
done

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# 1. own checkout -------------------------------------------------------------
# SOURCE belongs to other users (worktree and .git may even differ) —
# git refuses it without a safe.directory entry for each.
for d in "$SOURCE" "$SOURCE/.git"; do
  if ! git config --global --get-all safe.directory 2>/dev/null | grep -qxF "$d"; then
    git config --global --add safe.directory "$d"
    echo ">> safe.directory += $d"
  fi
done
if [ ! -d "$CLONE/.git" ]; then
  mkdir -p "$(dirname "$CLONE")"
  git clone "$SOURCE" "$CLONE"
  echo ">> cloned $SOURCE → $CLONE"
else
  echo "ok   clone $CLONE (origin $(git -C "$CLONE" remote get-url origin))"
fi

# 2. python env ---------------------------------------------------------------
(cd "$CLONE" && uv sync --quiet)
echo "ok   uv sync ($CLONE/.venv)"

# 3. shared libs / CLIs -------------------------------------------------------
mkdir -p "$HOME/.local/lib" "$HOME/.local/bin"
ln -sfn "$CLONE/port-keeper/scripts/screen_stack.sh" "$HOME/.local/lib/screen_stack.sh"
# The agent-side pkeeper: the vendorable stdlib client (HTTP to the
# shared daemon — register/launch/get/list). Replaces older copies.
chmod +x "$CLONE/port-keeper/src/port_keeper/client.py"
ln -sfn "$CLONE/port-keeper/src/port_keeper/client.py" "$HOME/.local/bin/pkeeper"
ln -sfn "$CLONE/scripts/bdirector" "$HOME/.local/bin/bdirector"
echo "ok   ~/.local/lib/screen_stack.sh, ~/.local/bin/{pkeeper,bdirector} → $CLONE"
if ! "$HOME/.local/bin/pkeeper" get blue-secretary dev voice-server -f port >/dev/null 2>&1; then
  echo "WARN pkeeper can't resolve blue-secretary/dev/voice-server — is the keeper up on :3000?" >&2
fi

# 4. secretary home -----------------------------------------------------------
if [ ! -d "$HOME_DIR/.git" ]; then
  "$CLONE/scripts/setup/create_secretary_home_repo.sh" "$HOME_DIR"
else
  echo "ok   home $HOME_DIR"
fi

# 5. configs + secrets --------------------------------------------------------
"$CLONE/scripts/bsec" init --env dev --single-user
mkdir -p "$CONFIG_DIR"
if [ ! -f "$CONFIG_DIR/local.env" ]; then
  umask 077
  cat > "$CONFIG_DIR/local.env" <<'EOF'
# Secrets for the blue-secretary stacks run by this user (sourced with
# set -a by run_blue_director.sh). Fill in, keep chmod 600.
GROQ_API_KEY=
EOF
  echo ">> created $CONFIG_DIR/local.env — fill in GROQ_API_KEY"
fi
chmod 600 "$CONFIG_DIR/local.env"

# 6. scoped PortKeeper minter -------------------------------------------------
# run_blue_director.sh mints per-service identities at stack boot via
# `pkeeper identity`, which authenticates with `master_key:` from this
# user's own port_keeper.yaml. For the dev stack that slot holds the
# scoped minter identity blue-secretary/dev/launcher — minted once by
# the keeper owner (registry.yaml stays theirs):
#
#   port-keeper identity blue-secretary dev launcher   # prints the key
#   port-keeper minter blue-secretary/dev/launcher \
#       blue-secretary/dev/* blue-secretary/shared/stt-server
#
# …then paste the key below. `blue-secretary/dev/*` covers every role
# the dev launcher mints; the shared stt-server needs its own exact
# scope. The keeper's global master key must NOT live here — it would
# re-expose minting for every group/env.
PK_YAML="$HOME/.config/port-keeper/port_keeper.yaml"
if [ ! -f "$PK_YAML" ]; then
  mkdir -p "$(dirname "$PK_YAML")"
  umask 077
  cat > "$PK_YAML" <<'EOF'
# PortKeeper client config for the dev stack launcher.
server_url: http://127.0.0.1:3000
# Scoped minter key — the identity key of blue-secretary/dev/launcher.
# Provision once as the keeper owner (registry.yaml owner):
#   port-keeper identity blue-secretary dev launcher
#   port-keeper minter blue-secretary/dev/launcher \
#       blue-secretary/dev/* blue-secretary/shared/stt-server
# and paste the printed key here (NOT the keeper's master key).
master_key:
EOF
  echo ">> created $PK_YAML — fill in master_key (scoped minter key)"
fi
chmod 600 "$PK_YAML"
if ! grep -qE '^master_key:[[:space:]]*[^[:space:]#]' "$PK_YAML"; then
  echo "TODO master_key is empty in $PK_YAML — needs the scoped minter key" >&2
fi

cat <<EOF

dev env ready for $(id -un).
  start:   bdirector -dev
  status:  bdirector -dev -S
  stop:    bdirector -dev -k env
  update:  git -C $CLONE pull --ff-only && bdirector -dev -k env && bdirector -dev
EOF
