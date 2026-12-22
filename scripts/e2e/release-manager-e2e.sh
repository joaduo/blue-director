#!/usr/bin/env bash
# release-manager-e2e.sh — full install circuit for the release
# installer/manager (docker/release/blue.sh + docker/release/blue):
#
#   serve the two scripts over local HTTP -> curl | bash (blue.sh
#   fetches `blue`) -> `blue` on PATH -> docker-missing guidance ->
#   blue up -> /health + app page -> mock blue-setup -> --dir remount
#   (recreate) -> --env spec drift -> stop/up/restart -> BLUE_IMAGE_URL
#   tarball update -> down/status/logs -> space/freespace/uninstall
#   lifecycle verbs.
#
# The stack under test is the TOY image in ./release-manager/image/
# (built locally, ~seconds): same shape as the real one — /health on
# :8766, an app page on :5177, the mock blue-setup on PATH. Only the
# manager mechanics are proven here; the real image is gated by
# scripts/e2e/release-e2e.sh.
#
# Everything disposable: temp HOME, temp state dirs, a throwaway
# container named blue-test-run, a localhost-only HTTP server. Needs a
# working docker daemon (the external world is real — only the image
# contents are fake).
#
#   scripts/e2e/release-manager-e2e.sh        run the whole circuit
#   KEEP=1 ...                                leave the temp workdir for postmortem
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
FIXTURES="$ROOT/scripts/e2e/release-manager"
# The workdir must live somewhere the docker VM can bind-mount:
# Docker Desktop/colima share $HOME but NOT $TMPDIR (/var/folders,
# /tmp) — a state dir under those mounts an empty dir in the
# container and every state assertion fails silently.
E2E_TMP="${E2E_TMP:-$HOME/.cache}"
mkdir -p "$E2E_TMP"
WORK="$(mktemp -d "$E2E_TMP/blue-mgr-e2e.XXXXXX")"
REAL_HOME="$HOME"
WEBROOT="$WORK/www"
FAKE="$WORK/home"
STATE_A="$WORK/state-a"
STATE_B="$WORK/state-b"
NAME="blue-test-run"
IMAGE="blue-release-test:latest"
HTTP_PID=""
PASS=0
FAIL=0

# System binaries needed by the scripts but not shipped in a bare
# PATH (macOS keeps docker/python3 in homebrew).
SYSBIN="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

say() { printf '\n=== %s ===\n' "$*"; }
ok()  { PASS=$((PASS + 1)); echo "ok   - $*"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL - $*"; }

check() { # check RC DESC — succeeds when rc is 0
  if [ "$1" = 0 ]; then ok "$2"; else bad "$2"; fi
}

# expect_grep PATTERN DESC — stdin is command output; on a mismatch the
# captured output is shown so failures self-diagnose.
expect_grep() {
  local pat="$1" desc="$2" out
  out="$(cat)"
  if printf '%s\n' "$out" | grep -q "$pat"; then
    ok "$desc"
  else
    bad "$desc"
    printf '%s\n' "$out" | head -10 | sed 's/^/     | /'
  fi
}

cleanup() {
  # Only the test container is removed — `blue-director` (the
  # manager's built-in default name) may be a REAL deployment on this
  # host; never touch it.
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  [ -z "$HTTP_PID" ] || kill "$HTTP_PID" 2>/dev/null || true
  if [ "${KEEP:-}" = 1 ]; then
    echo "KEEP=1 — workdir left at $WORK"
  else
    rm -rf "$WORK"
  fi
  echo
  echo "e2e: $PASS passed, $FAIL failed"
  [ "$FAIL" = 0 ]
}
trap cleanup EXIT

free_port() {
  python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()'
}

# BLUE CMD... — run the installed manager as the fake user.
BLUE() {
  env HOME="$FAKE" PATH="$FAKE/.local/bin:$SYSBIN" blue "$@"
}

command -v docker >/dev/null 2>&1 || { echo "e2e needs docker" >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "e2e needs a reachable docker daemon" >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "e2e needs python3 (local HTTP server)" >&2; exit 1; }

HTTP_PORT="$(free_port)"
APP_PORT="$(free_port)"
BASE="http://127.0.0.1:$HTTP_PORT"

# ---------------------------------------------------------------------
say "fixtures: toy image + local HTTP server (the two scripts)"
docker rm -f "$NAME" >/dev/null 2>&1 || true
docker image rm -f "$IMAGE" >/dev/null 2>&1 || true
mkdir -p "$WEBROOT" "$FAKE"
cp "$ROOT/docker/release/blue.sh" "$ROOT/docker/release/blue" "$WEBROOT/"
# docker CLI resolves contexts under $HOME/.docker — hand the fake
# HOME the real config so the daemon stays reachable.
[ ! -d "$REAL_HOME/.docker" ] || ln -s "$REAL_HOME/.docker" "$FAKE/.docker"

docker build -q -t "$IMAGE" --build-arg ALPINE_TAG=3.19 \
  -f "$FIXTURES/image/Dockerfile" "$FIXTURES" >/dev/null \
  || { echo "toy image build failed" >&2; exit 1; }
docker save -o "$WORK/image-v1.tar" "$IMAGE"
ok "toy image built (alpine 3.19)"

(cd "$WEBROOT" && python3 -m http.server "$HTTP_PORT" --bind 127.0.0.1 >/dev/null 2>&1) &
HTTP_PID=$!
sleep 1
curl -sf "$BASE/blue.sh" | grep -q 'BLUE_BASE_URL'
check $? "blue.sh served over local HTTP"

# ---------------------------------------------------------------------
say "docker-missing: OS-specific guidance, nothing installed"
# NOTE: no inner quotes inside "$( )" — bash 3.2 mis-parses them; every
# value here is space-free.
MISSING_OUT="$(curl -fsSL "$BASE/blue.sh" \
  | env -i PATH=/usr/bin:/bin HOME=$WORK/h1 BLUE_BASE_URL=$BASE bash 2>&1)"
rc=$?
[ "$rc" != 0 ] && echo "$MISSING_OUT" | grep -q 'Docker Desktop for Mac'
check $? "macOS guidance printed when docker CLI is absent"

mkdir -p "$WORK/fakebin"
printf '#!/bin/sh\necho Linux\n' > "$WORK/fakebin/uname"
chmod +x "$WORK/fakebin/uname"
LINUX_OUT="$(curl -fsSL "$BASE/blue.sh" \
  | env -i PATH=$WORK/fakebin:/usr/bin:/bin HOME=$WORK/h1 BLUE_BASE_URL=$BASE bash 2>&1)"
rc=$?
[ "$rc" != 0 ] && echo "$LINUX_OUT" | grep -q 'Docker Engine'
check $? "Linux guidance printed when docker CLI is absent"

DAEMON_OUT="$(curl -fsSL "$BASE/blue.sh" \
  | env -i PATH=$SYSBIN HOME=$FAKE DOCKER_HOST=tcp://127.0.0.1:1 BLUE_BASE_URL=$BASE bash 2>&1)"
rc=$?
[ "$rc" != 0 ] && echo "$DAEMON_OUT" | grep -qi 'daemon unreachable'
check $? "daemon-unreachable guidance printed when docker is down"

[ ! -e "$WORK/h1/.local/bin/blue" ]
check $? "nothing installed on the docker-missing path"

# ---------------------------------------------------------------------
say "curl | bash — real install into temp HOME"
# setsid strips the controlling terminal — the headless install must
# behave the same whether this script runs from a terminal or not
# (the real-install finding: auto-setup on an exhausted stdin hung).
INSTALL_OUT="$(curl -fsSL "$BASE/blue.sh" \
  | env -i PATH=$SYSBIN HOME=$FAKE TMPDIR=${TMPDIR:-/tmp} \
        BLUE_BASE_URL=$BASE BLUE_IMAGE=$IMAGE \
        BLUE_NAME=$NAME BLUE_PUBLISH=127.0.0.1:$APP_PORT:5177 \
        BLUE_DIR=$STATE_A \
        python3 -c 'import os; os.setsid(); os.execvp("bash", ["bash"])' 2>&1)"
rc=$?
echo "$INSTALL_OUT"
[ "$rc" = 0 ]
check $? "installer exited 0"

[ -x "$FAKE/.local/bin/blue" ]
check $? "'blue' installed on PATH (~/.local/bin)"

grep -q "BLUE_DIR=$STATE_A" "$FAKE/.config/blue-director/blue.conf"
check $? "installer pinned the --dir default in ~/.config/blue-director/blue.conf"

echo "$INSTALL_OUT" | grep -q "run 'blue setup'"
check $? "no-tty install prints the 'blue setup' pointer"

! echo "$INSTALL_OUT" | grep -q 'setup checklist'
check $? "no-tty install never auto-runs the setup checklist"

[ "$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null)" = running ]
check $? "container running"

docker exec "$NAME" curl -sf http://127.0.0.1:8766/health | expect_grep '"ok":true' "/health answers"

curl -sf "http://127.0.0.1:$APP_PORT/" | expect_grep '<div id="app">.*release 3.19' "app page answers on the published port (release 3.19)"

env HOME="$FAKE" PATH="$FAKE/.local/bin:$SYSBIN" command -v blue >/dev/null
check $? "'blue' resolves on the fake user's PATH"

# ---------------------------------------------------------------------
say "mock blue-setup — piped selections write the mock vault"
printf 'tester\nmock-pass-1\n' \
  | env HOME="$FAKE" PATH="$FAKE/.local/bin:$SYSBIN" \
    blue --name "$NAME" setup --only admin >/dev/null
rc=$?
[ "$rc" = 0 ] && grep -qx 'tester' "$STATE_A/mock-vault/clients"
check $? "admin step enrolled a client into the state dir (mock vault)"

docker exec "$NAME" blue-setup --check | expect_grep 'admin web-login clients.*1 enrolled' "blue-setup --check reports the enrolled client"

ABORT_OUT="$(docker exec -i "$NAME" blue-setup </dev/null 2>&1)"; rc=$?
[ "$rc" != 0 ] && echo "$ABORT_OUT" | grep -q 'not a terminal'
check $? "blue-setup aborts on a closed stdin — never auto-runs steps"

# ---------------------------------------------------------------------
say "manager lifecycle — status/logs/stop/up/restart"
BLUE --name "$NAME" status 2>&1 | expect_grep 'container: running' "blue status reports running"

BLUE --name "$NAME" logs 2>&1 | expect_grep 'release 3.19' "blue logs shows the release banner"

CID1="$(docker inspect -f '{{.Id}}' "$NAME")"
BLUE --name "$NAME" stop >/dev/null
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = exited ]
check $? "blue stop leaves an exited container"

BLUE --name "$NAME" up >/dev/null
CID2="$(docker inspect -f '{{.Id}}' "$NAME")"
[ "$CID1" = "$CID2" ] && [ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = running ]
check $? "blue up reuses the stopped container (same spec, docker start)"

BLUE --name "$NAME" restart >/dev/null
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = running ]
check $? "blue restart brings it back healthy"

BLUE --name "$NAME" up 2>&1 | expect_grep 'nothing to do' "blue up on a running same-spec container is a no-op"

# ---------------------------------------------------------------------
say "--dir remount — recreate on a different state dir, image untouched"
IMG1="$(docker inspect -f '{{.Image}}' "$NAME")"
BLUE --name "$NAME" --dir "$STATE_B" up >/dev/null
CID3="$(docker inspect -f '{{.Id}}' "$NAME")"
[ "$CID3" != "$CID1" ]
check $? "container recreated on --dir change"

docker inspect -f '{{range .Mounts}}{{.Source}}:{{.Destination}}{{end}}' "$NAME" \
  | grep -q "$STATE_B:/data"
check $? "/data now mounted from state-b"

[ "$(docker inspect -f '{{.Image}}' "$NAME")" = "$IMG1" ]
check $? "image untouched by the dir change"

printf 'mock-groq-key\n' \
  | env HOME="$FAKE" PATH="$FAKE/.local/bin:$SYSBIN" \
    blue --name "$NAME" setup --only groq >/dev/null
grep -qx 'blue-director|GROQ_API_KEY' "$STATE_B/mock-vault/registry"
check $? "setup writes land in the NEW state dir"

# ---------------------------------------------------------------------
say "--env drift — a spec knob recreate, then converge back to pinned"
BLUE --name "$NAME" --env beta up >/dev/null
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$NAME" \
  | grep -qx 'BLUE_ENV=beta'
check $? "--env beta recreated the container with BLUE_ENV=beta"

BLUE --name "$NAME" up >/dev/null
docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$NAME" \
  | grep -qx 'BLUE_ENV=prod'
check $? "flag-less up converged back to the pinned env (prod)"

# ---------------------------------------------------------------------
say "blue update — BLUE_IMAGE_URL tarball lane, recreated on new image id"
# Simulate a published tarball of a NEWER build while the local tag
# stays stale: rebuild the same tag on alpine 3.20, save it for the
# fake server, then restore the 3.19 image under the tag.
docker build -q -t "$IMAGE" --build-arg ALPINE_TAG=3.20 \
  -f "$FIXTURES/image/Dockerfile" "$FIXTURES" >/dev/null \
  || { echo "toy image rebuild failed" >&2; exit 1; }
docker save -o "$WEBROOT/blue-release-test.tar" "$IMAGE"
docker load -i "$WORK/image-v1.tar" >/dev/null

NEG_OUT="$(env HOME=$FAKE PATH=$FAKE/.local/bin:$SYSBIN \
  blue --name "$NAME" update 2>&1)"
rc=$?
[ "$rc" != 0 ] && echo "$NEG_OUT" | grep -q 'stack.sh'
check $? "update on a local ref without BLUE_IMAGE_URL points at stack.sh"

UPD_OUT="$(env HOME=$FAKE PATH=$FAKE/.local/bin:$SYSBIN \
  BLUE_IMAGE_URL=$BASE/blue-release-test.tar \
  blue --name "$NAME" update 2>&1)"
rc=$?
if [ "$rc" = 0 ]; then ok "blue update exits 0"; else
  bad "blue update exits 0"; printf '%s\n' "$UPD_OUT" | sed 's/^/     | /' | head -10
fi

curl -sf "http://127.0.0.1:$APP_PORT/" | expect_grep 'release 3.20' "app now serves release 3.20"

docker inspect -f '{{range .Mounts}}{{.Source}}:{{.Destination}}{{end}}' "$NAME" \
  | grep -q "$STATE_B:/data"
check $? "update preserved the state dir mount"

CID4="$(docker inspect -f '{{.Id}}' "$NAME")"
[ "$CID4" != "$CID3" ]
check $? "container recreated on the new image"

env HOME=$FAKE PATH=$FAKE/.local/bin:$SYSBIN \
  BLUE_IMAGE_URL=$BASE/blue-release-test.tar \
  blue --name "$NAME" update 2>&1 \
  | expect_grep 'already on the latest' "second update is a no-op"

# ---------------------------------------------------------------------
say "down / status / final up"
# The pinned config dir is STATE_A but the live container mounts
# STATE_B — `down` must report the container's actual mount.
DOWN_OUT="$(BLUE --name "$NAME" down 2>&1)"
echo "$DOWN_OUT" | grep -qF "state kept in $STATE_B"
check $? "blue down reports the container's live mount, not the pinned dir"

[ -z "$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null)" ]
check $? "blue down removes the container"

[ -d "$STATE_B/mock-vault" ] && [ -d "$STATE_A" ]
check $? "state dirs survive blue down"

BLUE --name "$NAME" status 2>&1 | expect_grep 'container: absent' "blue status reports absent after down"

BLUE --name "$NAME" up >/dev/null
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = running ]
check $? "blue up boots a fresh container on the existing state dir"

BLUE --name "$NAME" doctor 2>&1 | expect_grep 'daemon .*: reachable' "blue doctor reports a reachable daemon"
BLUE --name "$NAME" version 2>&1 | expect_grep "image .*: $IMAGE" "blue version reports the image ref"

# ---------------------------------------------------------------------
say "lifecycle verbs — space / freespace / uninstall"
# The final up above converged back to the pinned config default —
# the fresh container mounts STATE_A again.
BLUE --name "$NAME" space 2>&1 | expect_grep "$IMAGE" "blue space lists the managed image"

BLUE --name "$NAME" space 2>&1 | expect_grep "$STATE_A" "blue space lists the live state dir"

REFUSE_OUT="$(BLUE --name "$NAME" freespace 2>&1)"; rc=$?
[ "$rc" != 0 ] && echo "$REFUSE_OUT" | grep -q 'blue down'
check $? "freespace refuses while a container exists and points at down"

docker inspect "$NAME" >/dev/null 2>&1 && docker image inspect "$IMAGE" >/dev/null 2>&1
check $? "the refusal touched neither container nor image"

FREECLR_OUT="$(BLUE --name "$NAME" freespace --clear-user-data 2>&1)"; rc=$?
echo "$FREECLR_OUT"
[ "$rc" = 0 ]
check $? "freespace --clear-user-data exits 0 with a live container"

[ -z "$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null)" ]
check $? "freespace --clear-user-data removed the container"

! docker image inspect "$IMAGE" >/dev/null 2>&1
check $? "freespace --clear-user-data removed the image"

[ ! -d "$STATE_A" ]
check $? "freespace --clear-user-data deleted the mounted state dir"

# Rebuild the image straight from the fixture context — layer cache
# makes it near-instant — so the keep-dir lane has an image to drop.
docker build -q -t "$IMAGE" --build-arg ALPINE_TAG=3.20 \
  -f "$FIXTURES/image/Dockerfile" "$FIXTURES" >/dev/null
check $? "image rebuilt for the keep-dir freespace lane"

FREE_OUT="$(BLUE --name "$NAME" --dir "$STATE_B" freespace 2>&1)"; rc=$?
echo "$FREE_OUT"
[ "$rc" = 0 ] && ! docker image inspect "$IMAGE" >/dev/null 2>&1 && [ -d "$STATE_B" ]
check $? "freespace removes the image but keeps the state dir"

echo "$FREE_OUT" | grep -qF "$STATE_B" && echo "$FREE_OUT" | grep -q -- '--clear-user-data'
check $? "freespace names the kept dir and the --clear-user-data pointer"

BLUE --name "$NAME" freespace 2>&1 | expect_grep 'not present' "freespace is graceful when the image is already gone"

UNIN_OUT="$(BLUE --name "$NAME" --dir "$STATE_B" uninstall 2>&1)"; rc=$?
echo "$UNIN_OUT"
[ "$rc" = 0 ]
check $? "blue uninstall exits 0"

[ ! -e "$FAKE/.local/bin/blue" ]
check $? "uninstall removed the installed 'blue' binary"

[ ! -f "$FAKE/.config/blue-director/blue.conf" ]
check $? "uninstall removed the manager config"

[ -d "$STATE_B" ]
check $? "uninstall keeps the user data dir"

echo "$UNIN_OUT" | grep -qF "$STATE_B"
check $? "uninstall names the kept dir the user must delete by hand"

# Re-seat an installed copy, then uninstall --clear-user-data via the
# repo file itself: the PATH copy must still be found and removed,
# while the file doing the uninstalling (not on PATH) is left alone.
cp "$WEBROOT/blue" "$FAKE/.local/bin/blue"
chmod +x "$FAKE/.local/bin/blue"
env HOME=$FAKE PATH=$FAKE/.local/bin:$SYSBIN \
  bash "$ROOT/docker/release/blue" --dir "$STATE_B" uninstall --clear-user-data >/dev/null 2>&1
rc=$?
[ "$rc" = 0 ]
check $? "uninstall --clear-user-data from a non-PATH file exits 0"

[ ! -e "$FAKE/.local/bin/blue" ] && [ ! -d "$STATE_B" ] && [ -f "$ROOT/docker/release/blue" ]
check $? "it removed the PATH copy and the state dir, never the source file"
