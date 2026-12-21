#!/usr/bin/env bash
# Install Blue Director — three commands: state dir, container, setup.
# DATA_DIR picks the host state dir — the same knob as the --dir flag
# of install-full.sh and docker/release/stack.sh.
set -e

DATA_DIR="${DATA_DIR:-$HOME/blue-director-data}"
NAME="${NAME:-blue-director}"
PUBLISH="${PUBLISH:-8080:5177}"

mkdir -p "$DATA_DIR"
DATA_DIR="$(cd "$DATA_DIR" && pwd)"   # relative -v source = named volume
docker run -d --init --name "$NAME" -p "$PUBLISH" \
  -v "$DATA_DIR:/data" ghcr.io/joaduo/blue-director:latest
docker exec -it "$NAME" blue-setup
