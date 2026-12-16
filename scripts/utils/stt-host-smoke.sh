#!/usr/bin/env bash
# Host-only smoke lane for the shared STT service: boots the real
# FastAPI app on localhost against the smallest practical multilingual
# mlx-whisper model (mlx-community/whisper-tiny) and exercises the real
# service flow — POST /transcribe on real speech audio, optionally the
# WS /stream ready/audio/final path. This is the real-model counterpart
# of the hermetic unit suite — it never runs in CI.
#
#   scripts/utils/stt-host-smoke.sh                  # `say`-generated speech
#   scripts/utils/stt-host-smoke.sh --audio take.ogg
#   scripts/utils/stt-host-smoke.sh --port 8973 --stream
#
# Prerequisites: .venv (uv sync), mlx_whisper (macOS), ffmpeg, `say`
# when no --audio is given, and network on the first run for the
# tiny-model download. Prints "SKIP: <reason>" and exits 0 when a
# prerequisite is missing; non-zero is a real failure.
#
# The service runs with a disposable HOME (empty config, defaults) and
# BLUEDIRECTOR_NO_AUTH=1 — local smoke only. The model id comes from
# BLUEBUTTON_STT_MODEL (default whisper-tiny); nothing is written into
# the repo or the real config.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
PY="$ROOT/.venv/bin/python"
MODEL="${BLUEBUTTON_STT_MODEL:-mlx-community/whisper-tiny}"

AUDIO=""
PORT=""
STREAM=""
while [ $# -gt 0 ]; do
  case "$1" in
    --audio) AUDIO="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --stream) STREAM=1; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "stt-host-smoke: unknown arg $1" >&2; exit 2 ;;
  esac
done

skip() { echo "SKIP: $1"; exit 0; }

[ -x "$PY" ] || { echo "no $PY — run 'uv sync' first" >&2; exit 2; }
"$PY" -c "import mlx_whisper" 2>/dev/null \
  || skip "mlx_whisper not installed (the smoke lane needs a Mac host)"
if [ -z "$AUDIO" ]; then
  command -v say >/dev/null || skip "no 'say' and no --audio supplied"
fi
command -v ffmpeg >/dev/null \
  || skip "ffmpeg needed (audio verification/conversion)"
command -v curl >/dev/null || skip "curl needed for the health check"

SRV_PID=""
TMP="$(mktemp -d "${TMPDIR:-/tmp}/stt-host-smoke.XXXXXX")"
cleanup() {
  [ -n "$SRV_PID" ] && kill "$SRV_PID" 2>/dev/null || true
  wait "$SRV_PID" 2>/dev/null || true
  rm -rf "$TMP"
}
trap cleanup EXIT

# Generated speech: say -> aiff -> 16 kHz mono wav (posted as a
# container; the service decodes it through ffmpeg itself).
if [ -z "$AUDIO" ]; then
  say -o "$TMP/speech.aiff" \
    "Hello. This is a short smoke test of the shared speech to text service."
  ffmpeg -v error -y -i "$TMP/speech.aiff" -ar 16000 -ac 1 "$TMP/speech.wav"
  AUDIO="$TMP/speech.wav"
fi
[ -f "$AUDIO" ] || { echo "stt-host-smoke: no such audio: $AUDIO" >&2; exit 2; }
# The audio must actually carry samples — `say -o` can emit a
# header-only file on hosts without a usable speech voice/session.
command -v ffmpeg >/dev/null || skip "ffmpeg needed to verify audio input"
ffmpeg -v error -y -i "$AUDIO" -f f32le -ac 1 -ar 16000 "$TMP/audio.f32" \
  || skip "cannot decode --audio $AUDIO through ffmpeg"
[ -s "$TMP/audio.f32" ] \
  || skip "audio input is empty ($AUDIO — 'say' produces no output on this host?)"

if [ -z "$PORT" ]; then
  PORT="$("$PY" -c 'import socket
s = socket.socket(); s.bind(("127.0.0.1", 0))
print(s.getsockname()[1]); s.close()')"
fi
URL="http://127.0.0.1:$PORT"

# Disposable home/config: HOME points at a scratch dir so the service
# sees an empty config.yaml (all defaults) and writes no state into the
# real one. HF_HOME keeps the real hub cache so the tiny model
# downloads once, not every run.
SMOKE_HOME="$TMP/home"
mkdir -p "$SMOKE_HOME"
export HF_HOME="${HF_HOME:-$HOME/.cache/huggingface}"

cd "$ROOT"
echo "+ env HOME=$SMOKE_HOME BLUEDIRECTOR_HOME=$SMOKE_HOME \\"
echo "    BLUEDIRECTOR_NO_AUTH=1 BLUEBUTTON_STT_MODEL=$MODEL \\"
echo "    $PY -m bluedirector voice stt --port $PORT"
env -u PKEEPER_IDENTITY -u PKEEPER_IDENTITY_KEY \
  HOME="$SMOKE_HOME" BLUEDIRECTOR_HOME="$SMOKE_HOME" \
  BLUEDIRECTOR_NO_AUTH=1 BLUEBUTTON_STT_MODEL="$MODEL" \
  "$PY" -m bluedirector voice stt --port "$PORT" >"$TMP/stt.log" 2>&1 &
SRV_PID=$!

up=""
for _ in $(seq 1 240); do
  if curl -fsS "$URL/health" >/dev/null 2>&1; then up=1; break; fi
  kill -0 "$SRV_PID" 2>/dev/null || break
  sleep 0.5
done
if [ -z "$up" ]; then
  echo "stt service did not come up — log follows" >&2
  cat "$TMP/stt.log" >&2
  exit 1
fi
echo "stt service up on $URL (model $MODEL)"

EXTRA=()
if [ -n "$STREAM" ]; then
  EXTRA+=(--stream --audio-f32 "$TMP/audio.f32")
fi
echo "+ $PY scripts/utils/stt_host_smoke.py \\"
echo "    --url $URL --audio $AUDIO --expect-model $MODEL ${EXTRA[*]}"
"$PY" "$ROOT/scripts/utils/stt_host_smoke.py" \
  --url "$URL" --audio "$AUDIO" --expect-model "$MODEL" "${EXTRA[@]}"
echo "stt-host-smoke: PASS"
