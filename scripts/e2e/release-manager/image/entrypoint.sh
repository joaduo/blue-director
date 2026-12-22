#!/usr/bin/env bash
# blue-entrypoint — the toy release image's PID 1. Two busybox httpd
# instances on one docroot:
#   :8766/health  -> {"ok":true}   (the installer/manager health gate)
#   :PORT/        -> <div id="app"> release page (the published app)
# The page is written at boot so the RELEASE_VERSION baked into the
# image shows up in `curl` output — that's how tests tell an old
# container from an updated one.
set -e

WWW=/www
PORT="${BLUE_WEB_PORT:-5177}"
VERSION="${RELEASE_VERSION:-unknown}"

printf '<div id="app"><h1>blue testbed</h1><p>release %s</p></div>\n' \
  "$VERSION" > "$WWW/index.html"
printf '{"ok":true,"release":"%s"}\n' "$VERSION" > "$WWW/health"

httpd -f -p 8766 -h "$WWW" &
httpd -f -p "$PORT" -h "$WWW" &

echo "blue testbed release $VERSION — health :8766, app :$PORT"
wait
