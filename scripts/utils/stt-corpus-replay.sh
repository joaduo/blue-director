#!/usr/bin/env bash
# Replay an annotated STT corpus against the in-process shared STT
# service (real silero gate + whisper) and print the per-take table:
# gate verdict, speech/total ms, WER and punctuation errors.
#
#   scripts/utils/stt-corpus-replay.sh --corpus ~/src/stt-corpus
#   STT_CORPUS_DIR=~/src/stt-corpus scripts/utils/stt-corpus-replay.sh
#   scripts/utils/stt-corpus-replay.sh --source raw     # replay uploaded blobs
#   scripts/utils/stt-corpus-replay.sh --json out.json  # machine-readable
#   scripts/utils/stt-corpus-replay.sh --test           # unittest wrapper
#
# Exit 1 when any annotated take fails (gate mismatch, silence not
# surfaced as silence, or a WER/punctuation bar the annotation sets).
# Corpus format: docs/reference/stt-corpus.md.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "no $PY — run 'uv sync' first" >&2; exit 2; }
cd "$ROOT"

if [ "${1:-}" = "--test" ]; then
  shift
  if [ -n "${1:-}" ]; then export STT_CORPUS_DIR="$1"; fi
  exec "$PY" -m unittest tests.test_stt_corpus -v
fi
exec "$PY" -m bluedirector.voice.corpus "$@"
