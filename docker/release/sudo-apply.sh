#!/usr/bin/env bash
# sudo-apply.sh — reconcile the optional passwordless-sudo drop-in for
# the service account with the persisted lane state. ROOT ONLY —
# provision.sh runs it on every boot (the drop-in lives in the
# container layer, not on /data) and blue-setup's root wrapper re-runs
# it after a toggle so the change applies immediately.
#
#   RELEASE_SUDO=on   → /etc/sudoers.d/blue:
#                       `<svc> ALL=(ALL) NOPASSWD:ALL` (root:root 0440,
#                       written to a temp file and visudo -cf-validated
#                       before install — a rejected file never lands)
#   anything else     → the drop-in is removed (default OFF)
#
# Desired state resolves from -e BLUE_SUDO=on|off first (a deploy-time
# override), then the lane files the same way setup.sh reads them —
# release.env, then docker-single.env (multi lane; last wins). There
# is deliberately no service-account path to enabling this: blue-setup
# only writes the lane key, root performs the reconcile.
set -euo pipefail

SVC_USER="${BLUE_SVC_USER:-blue}"
SVC_HOME="$(getent passwd "$SVC_USER" | cut -d: -f6)"
[ -n "$SVC_HOME" ] || { echo "sudo-apply: no such user '$SVC_USER'" >&2; exit 1; }
CONF="$SVC_HOME/.config/blue-director"
DROP_IN=/etc/sudoers.d/blue

[ "$(id -u)" = 0 ] \
  || { echo "sudo-apply: must run as root" >&2; exit 1; }

want="${BLUE_SUDO:-}"
if [ -z "$want" ]; then
  RELEASE_SUDO=""
  for f in "$CONF/release.env" "$CONF/docker-single.env"; do
    [ ! -f "$f" ] || . "$f"
  done
  want="${RELEASE_SUDO:-off}"
fi
case "$want" in on|yes|1|true) want=on ;; *) want=off ;; esac

if [ "$want" = on ]; then
  mkdir -p "$(dirname "$DROP_IN")"
  tmp="$(mktemp /tmp/blue-sudoers.XXXXXX)"
  {
    echo "# blue-director release — optional passwordless sudo for the"
    echo "# service account (blue-setup 'sudo' step / RELEASE_SUDO=on)."
    printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$SVC_USER"
  } > "$tmp"
  chmod 440 "$tmp"
  if visudo -cf "$tmp" >/dev/null; then
    install -m 440 -o root -g root "$tmp" "$DROP_IN"
    [ -z "${BLUE_SUDO_APPLY_QUIET:-}" ] \
      && echo ">> sudo: $DROP_IN installed ($SVC_USER NOPASSWD)"
  else
    echo "sudo-apply: drop-in failed visudo -cf — left uninstalled" >&2
    rm -f "$tmp"
    exit 1
  fi
  rm -f "$tmp"
elif [ -f "$DROP_IN" ]; then
  rm -f "$DROP_IN"
  [ -z "${BLUE_SUDO_APPLY_QUIET:-}" ] \
    && echo ">> sudo: $DROP_IN removed (passwordless sudo off)"
fi
