#!/usr/bin/env bash
# e2e-env-reset.sh <env> — reset a disposable live-e2e env to a clean
# slate: -k env the stack, wipe its secretary home + docker named
# volumes, relaunch. Built for `dev_e2e` (docs/operations/dev-as-secretary.md)
# but works for any env launched via `bdirector -<env>`.
#
#   scripts/e2e/e2e-env-reset.sh dev_e2e                 # fresh reset + relaunch
#   scripts/e2e/e2e-env-reset.sh dev_e2e --profile fixture
#   scripts/e2e/e2e-env-reset.sh dev_e2e --no-launch     # kill + wipe only
#   scripts/e2e/e2e-env-reset.sh dev_e2e -- -br # extra bdirector args
#
# Order: kill → wipe → relaunch.
#
# Wiped:   the env's secretary home contents (state dirs like
#          .storage/, plans/, memory/, temp/, caches, logs — a `fixtures/`
#          dir at the home root survives; a `.git` home repo is reset
#          --hard afterwards so the tracked skel comes back), plus the
#          env's docker named volumes (blue-agent-<env>-*-home /
#          -projects / -state, blue-director-<env>-git, ...) so
#          containers re-provision from zero.
# Kept:    keeper port records (stable ports across resets), the shared
#          gitserver repos (the worker re-clones), the compose project
#          dir + .env (regenerated on up), shared services (port-keeper,
#          stt, shared sidecar, gitserver).
#
# Profiles (--profile):
#   fresh    (default) empty home — boot-from-zero smoke.
#   fixture  wipe, then restore a canned home from
#            tests/fixtures/e2e-home/ ($E2E_FIXTURE_DIR overrides) —
#            the "boots over old state" case.
#
# Resetting is a harness decision, not part of the suite: the flow is
# reset → `scripts/e2e/e2e-live.sh <env>`.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
BSEC="$ROOT/scripts/bsec"
GROUP=blue-secretary

export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

ENV=""
PROFILE="fresh"
HOME_ARG=""
LAUNCH=1
PASS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --profile)   PROFILE="${2:?--profile needs fresh|fixture}"; shift ;;
    --home)      HOME_ARG="${2:?--home needs a directory}"; shift ;;
    --no-launch) LAUNCH=0 ;;
    --)          shift; PASS=("$@"); break ;;
    -h|--help)   sed -n '2,40p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*)          echo "e2e-env-reset: unknown option '$1'" >&2; exit 1 ;;
    *)
      [ -z "$ENV" ] || { echo "e2e-env-reset: one env only" >&2; exit 1; }
      ENV="$1" ;;
  esac
  shift
done

die() { echo "e2e-env-reset: $*" >&2; exit 1; }
warn() { echo "e2e-env-reset: $*" >&2; }

[ -n "$ENV" ] || die "usage: e2e-env-reset.sh <env> [--profile fresh|fixture] [--home DIR] [--no-launch]"
[[ "$ENV" =~ ^[A-Za-z0-9_-]+$ ]] || die "invalid env name '$ENV'"
case "$PROFILE" in fresh|fixture) ;; *) die "unknown profile '$PROFILE' (fresh|fixture)" ;; esac

# ----------------------------------------------------------------------
# Home resolution — same precedence bdirector applies: explicit flag,
# then the dockerized secagent's configured path, then the
# BLUE_SECRETARY_<ENV>_HOME override, the launch profile's home_dir
# key, and finally <user>/projects/<env>.
# ----------------------------------------------------------------------
ENV_VAR="BLUE_SECRETARY_$(printf '%s' "$ENV" | tr 'a-z-' 'A-Z_')_HOME"

resolve_home() {
  if [ -n "$HOME_ARG" ]; then
    printf '%s\n' "$HOME_ARG"
    return 0
  fi
  if [ -x "$BSEC" ]; then
    local dhome
    dhome="$("$BSEC" docker home --env "$ENV" 2>/dev/null | grep -E '^/' || true)"
    [ -n "$dhome" ] && { printf '%s\n' "$dhome"; return 0; }
  fi
  if [ -n "${!ENV_VAR:-}" ]; then
    printf '%s\n' "${!ENV_VAR}"
    return 0
  fi
  local hd=""
  if command -v pkeeper >/dev/null 2>&1; then
    hd="$(pkeeper launch "$GROUP" "$ENV" home_dir 2>/dev/null || true)"
  fi
  if [ -n "$hd" ]; then
    printf '%s\n' "$hd"
  elif [ "$(uname -s)" = Linux ]; then
    printf '%s\n' "${XDG_DATA_HOME:-$HOME/.local/share}/blue-secretary/$ENV"
  else
    printf '%s\n' "$HOME/projects/$ENV"
  fi
}

HOME_DIR="$(resolve_home)"
HOME_DIR="$(cd "$HOME_DIR" 2>/dev/null && pwd)" \
  || die "secretary home not found: $HOME_DIR (pass --home, or provision the env first)"
# Wipe guard — never point rm/git-clean at a landmark dir.
case "$HOME_DIR" in
  /|"$HOME"|"$ROOT"|"$HOME/projects") die "refusing to wipe '$HOME_DIR'" ;;
esac

echo "e2e-env-reset: env=$ENV profile=$PROFILE home=$HOME_DIR"

# ----------------------------------------------------------------------
# 1 — kill the env's stack (also downs its docker containers)
# ----------------------------------------------------------------------
# The env tears down through whichever implementation booted it — the
# Python launcher by default, the frozen bash as a fallback.
LAUNCHER="$ROOT/scripts/blauncher/blauncher"
# LAUNCHER="$ROOT/scripts/run_blue_director.sh"   # legacy bash fallback
[[ -x $LAUNCHER ]] || LAUNCHER="$ROOT/scripts/run_blue_director.sh"

"$LAUNCHER" -k env -e "$ENV" --home "$HOME_DIR" \
  || warn "kill reported errors — continuing (env may already be down)"

# ----------------------------------------------------------------------
# 2 — wipe the secretary home (everything but fixtures/; a .git home
#     repo restores its tracked skel via reset --hard)
# ----------------------------------------------------------------------
if [ -d "$HOME_DIR/.git" ]; then
  git -C "$HOME_DIR" clean -fdx -e fixtures
  git -C "$HOME_DIR" reset --hard -q
else
  for entry in "$HOME_DIR"/* "$HOME_DIR"/.[!.]* "$HOME_DIR"/..?*; do
    [ -e "$entry" ] || continue
    [ "$entry" = "$HOME_DIR/fixtures" ] && continue
    rm -rf "$entry"
  done
fi
# State dirs the home repo can't track (empty dirs) — recreate so the
# first boot sees the same shape scripts/setup/create_secretary_home_repo.sh leaves.
mkdir -p "$HOME_DIR/.storage" "$HOME_DIR/plans" "$HOME_DIR/memory" "$HOME_DIR/temp"

# ----------------------------------------------------------------------
# 3 — wipe the env's docker volumes; containers are already downed by
#     -k env, the sweep catches strays. Compose labels its volumes with
#     the project (= env) name; the name-prefix pass catches
#     label-less leftovers.
# ----------------------------------------------------------------------
if command -v docker >/dev/null 2>&1; then
  stray="$(docker ps -a --format '{{.Names}}' 2>/dev/null \
    | grep -E "^blue-(agent|secagent|director|guard)-${ENV}(-|$)" || true)"
  if [ -n "$stray" ]; then
    echo "$stray" | xargs docker rm -f >/dev/null 2>&1 || true
  fi
  vols="$({ docker volume ls -q \
        --filter "label=com.docker.compose.project=$ENV" 2>/dev/null;
      docker volume ls -q 2>/dev/null \
        | grep -E "^blue-(agent|secagent|director|guard)-${ENV}(-|\$)" || true;
    } | sort -u)"
  if [ -n "$vols" ]; then
    echo "$vols" | xargs docker volume rm 2>/dev/null || true
    echo "e2e-env-reset: removed volumes: $(echo "$vols" | tr '\n' ' ')"
  fi
else
  warn "docker not on PATH — skipping volume wipe"
fi

# ----------------------------------------------------------------------
# 4 — profile: restore the canned home over the wiped one
# ----------------------------------------------------------------------
if [ "$PROFILE" = fixture ]; then
  FIXTURE_DIR="${E2E_FIXTURE_DIR:-$ROOT/tests/fixtures/e2e-home}"
  [ -d "$FIXTURE_DIR" ] || die "fixture home not found: $FIXTURE_DIR"
  cp -R "$FIXTURE_DIR/." "$HOME_DIR/"
  echo "e2e-env-reset: fixture restored from $FIXTURE_DIR"
fi

# ----------------------------------------------------------------------
# 5 — relaunch
# ----------------------------------------------------------------------
if [ "$LAUNCH" = 1 ]; then
  bdirector "-$ENV" ${PASS[@]+"${PASS[@]}"}
else
  echo "e2e-env-reset: $ENV reset — relaunch with: bdirector -$ENV"
fi
