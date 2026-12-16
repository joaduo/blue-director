#!/usr/bin/env bash
# Share this checkout between the secretary user and other blueagents
# members (e.g. the repo owner): normalize ownership, group-writable perms, setgid
# dirs, and an inheriting blueagents ACL so files created by EITHER
# user stay group-writable regardless of their umask — ownership of
# new files still follows whoever wrote them, and that's fine.
#
#   scripts/utils/share-repo.sh [repo-path]   # default: this repo
#
# Needs sudo (re-chowns files the other developer owns); it re-execs
# itself under sudo when run as a normal user. Idempotent — safe to
# re-run after the other user has left files behind.
set -euo pipefail

REPO="${1:-$(cd "$(dirname "$0")/../.." && pwd)}"
OWNER="${REPO_OWNER:-secretary}"
GROUP="${REPO_GROUP:-blueagents}"
ACL="group:$GROUP allow read,write,execute,delete,append,add_file,add_subdirectory,file_inherit,directory_inherit"

if [ "$(id -u)" -ne 0 ]; then
  exec sudo REPO_OWNER="$OWNER" REPO_GROUP="$GROUP" "$0" "$REPO"
fi
[ -d "$REPO/.git" ] || { echo "not a git checkout: $REPO" >&2; exit 2; }

# 1. Normalize ownership — commits from the other user leave objects
#    and index files under their name.
chown -R "$OWNER:$GROUP" "$REPO"

# 2. Baseline perms + setgid: group read/write everywhere; new files
#    and dirs inherit the group even without the ACL.
chmod -R u+rwX,g+rwX,o-w "$REPO"
find "$REPO" -type d -exec chmod g+s {} +

# 3. Inheriting ACL on dirs — the piece that survives future edits:
#    anything created inside picks up a group-writable ACL no matter
#    the creator's umask.
find "$REPO" -type d -exec chmod +a "$ACL" {} +

# 4. Git shared mode (as the owner, so .git/config keeps sane
#    ownership): objects/refs stay group-writable per push/pull.
sudo -u "$OWNER" git -C "$REPO" config core.sharedRepository group

echo "done: $REPO is shared as $OWNER:$GROUP."
echo "each additional editor needs this once, as their own user:"
echo "  git config --global --add safe.directory $REPO"
