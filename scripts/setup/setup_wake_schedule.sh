#!/usr/bin/env bash
# setup_wake_schedule.sh — one-time, interactive-sudo grant that lets
# the director's OS user schedule wake alarms for the
# host_sleep tool.
#
# `pmset schedule` is root-only, so this installs an args-pinned
# fragment /etc/sudoers.d/blue-secretary-wake-<user> covering just the
# wake-family verbs (wake / wakeorpoweron scheduling, cancels) plus
# `pmset sleepnow` — the tool's last-resort sleep path for a service
# user with no GUI session (the dev-as-secretary layout). Shutdown/
# restart events and bare pmset stay root-only. Run it once per user
# that launches a stack:
#
#   sudo scripts/setup/setup_wake_schedule.sh              # grants $SUDO_USER
#   sudo scripts/setup/setup_wake_schedule.sh secretary    # dev-as-secretary
#
# Idempotent — re-running refreshes the fragment. Revoke by deleting
# the fragment.

set -euo pipefail

SUDOERS_DIR=/etc/sudoers.d
PMSET=/usr/bin/pmset

if [ "$(id -u)" -ne 0 ]; then
    echo "run with sudo: sudo $0 [USER ...]" >&2
    exit 1
fi
[ -x "$PMSET" ] || { echo "$PMSET not found — macOS only" >&2; exit 1; }

users=("$@")
if [ "${#users[@]}" -eq 0 ]; then
    if [ -z "${SUDO_USER:-}" ] || [ "${SUDO_USER}" = root ]; then
        echo "usage: sudo $0 USER [USER ...]" >&2
        exit 64
    fi
    users=("$SUDO_USER")
fi

for user in "${users[@]}"; do
    id "$user" >/dev/null 2>&1 || { echo "no such user: $user" >&2; exit 1; }
    frag="$SUDOERS_DIR/blue-secretary-wake-$user"
    tmp="$(mktemp -t blue-secretary-wake)"
    cat > "$tmp" <<EOF
# blue-secretary host_sleep: $user may schedule/cancel wake-family
# power events and sleep the host via pmset — nothing else. Installed
# by scripts/setup/setup_wake_schedule.sh; delete this file to revoke.
$user ALL=(root) NOPASSWD: $PMSET schedule wake *, $PMSET schedule wakeorpoweron *, $PMSET schedule cancel *, $PMSET sched cancelall, $PMSET sleepnow
EOF
    chmod 440 "$tmp"
    visudo -cf "$tmp" >/dev/null
    install -m 440 -o root -g wheel "$tmp" "$frag"
    rm -f "$tmp"
    echo ">> installed $frag"
    if sudo -n -u "$user" sudo -n -l "$PMSET" schedule \
            wake "01/01/2030 00:00:00" >/dev/null 2>&1; then
        echo ">> verified: $user may 'pmset schedule wake *' passwordless"
    else
        echo "!! could not verify non-interactively — check:" \
            "sudo -u $user sudo -l $PMSET" >&2
    fi
done
