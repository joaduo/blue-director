#!/usr/bin/env bash
# create_secretary_home_repo.sh [DIR] — mint a secretary home repo.
#
# Copies home-skel/ (AGENTS.md, .devin rules, scripts/secretary-tools,
# .gitignore) and git-inits the home (its own repo, ignored by the
# parent checkout). The home only holds state + persona — DIR is the
# workspace repo later cloned into the secretary OS user's projects.
# Default DIR: ~/src/secretary-home (the repo of record).
#
# YAML configs are caller-side — seed them once per unix user with
# `bsec init [--env dev|beta]` (~/.config/blue-director/), and drop
# API keys in ~/.config/blue-director/local.env. Launch with
# scripts/blauncher/blauncher --home DIR (or bdirector's HOME_DIR /
# Port Keeper home_dir key).

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEST="${1:-$HOME/src/secretary-home}"

mkdir -p "$DEST"
cp -R "$ROOT/home-skel/." "$DEST/"
mkdir -p "$DEST/.storage/conversations" "$DEST/.storage/recordings" \
  "$DEST/.storage/voices" "$DEST/memory" "$DEST/plans"

if [ ! -d "$DEST/.git" ]; then
  git -C "$DEST" init -q
  git -C "$DEST" add -A
  git -C "$DEST" commit -qm "Bootstrap secretary home" >/dev/null 2>&1 \
    || echo "note: initial commit skipped (no git identity?)"
fi

echo "home ready: $DEST"
echo "  next: bsec init [--env dev|beta]  # ~/.config/blue-director/ yamls"
echo "        add ~/.config/blue-director/local.env (GROQ_API_KEY, ...)"
echo "  launch: scripts/blauncher/blauncher --home $DEST"
