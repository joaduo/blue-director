#!/usr/bin/env bash
# Install Blue Director — three commands: state dir, container, setup.
set -e

DATA_DIR="${DATA_DIR:-$HOME/blue-director-data}"
NAME="${NAME:-blue-director}"
PUBLISH="${PUBLISH:-8080:5177}"

mkdir -p "$DATA_DIR"
docker run -d --init --name "$NAME" -p "$PUBLISH" \
  -v "$DATA_DIR:/data" ghcr.io/joaduo/blue-director:latest
docker exec -it "$NAME" blue-setup
