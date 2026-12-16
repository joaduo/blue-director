#!/usr/bin/env python3
"""Real-model smoke assertions against a running shared STT service.

Companion to ``scripts/utils/stt-host-smoke.sh``: posts an audio file
to ``/transcribe`` and checks the response contract — HTTP success,
JSON shape, silence-gate report fields when the gate ran, a non-empty
transcript for clear speech, and the trace's model id. ``--stream``
additionally proves the ``WS /stream`` ready/audio/final flow on raw
f32le. No assertion is made on the transcript text itself — the tiny
model is approximate and multilingual accuracy is not the point.

Exits 0 when every check passed, 1 otherwise.
"""

import argparse
import json
import sys
import time
import urllib.request

from websockets.sync.client import connect

AUDIO_BLOCK_BYTES = 2048 * 4  # STREAM_AUDIO_BLOCK f32le


def check(ok: bool, label: str, detail: str = "") -> bool:
    print(("ok   " if ok else "FAIL ") + label + (f" — {detail}" if detail else ""))
    return ok


def run_stream(base: str, f32_path: str, timeout: float) -> bool:
    ws_url = "ws" + base[base.index(":"):] + "/stream"
    raw = open(f32_path, "rb").read()
    tail = b"\x00" * 16000 * 4  # 1 s of silence closes the utterance
    ok = True
    events = []
    with connect(ws_url, open_timeout=15) as ws:
        first = json.loads(ws.recv(timeout=15))
        ok &= check(
            first.get("type") == "ready", "stream ready", str(first)
        )
        for off in range(0, len(raw), AUDIO_BLOCK_BYTES):
            ws.send(raw[off : off + AUDIO_BLOCK_BYTES])
        for off in range(0, len(tail), AUDIO_BLOCK_BYTES):
            ws.send(tail[off : off + AUDIO_BLOCK_BYTES])
        deadline = time.monotonic() + timeout
        final = None
        while time.monotonic() < deadline and final is None:
            try:
                ev = json.loads(
                    ws.recv(timeout=max(1.0, deadline - time.monotonic()))
                )
            except Exception:
                break
            events.append(ev)
            if ev.get("type") == "final":
                final = ev
    kinds = [e.get("type") for e in events]
    print("     stream events: " + " ".join(kinds))
    ok &= check(final is not None, "stream final received")
    if final is not None:
        ok &= check(
            bool((final.get("text") or "").strip()),
            "stream final has text",
            repr(final.get("text")),
        )
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", required=True, help="service base URL")
    ap.add_argument("--audio", required=True, help="audio file to post")
    ap.add_argument("--expect-model", default=None)
    ap.add_argument("--timeout", type=float, default=180)
    ap.add_argument(
        "--stream", action="store_true",
        help="also exercise WS /stream (needs --audio-f32)",
    )
    ap.add_argument(
        "--audio-f32", default=None,
        help="raw f32le 16 kHz mono render of --audio for --stream",
    )
    a = ap.parse_args()
    base = a.url.rstrip("/")
    ok = True

    data = open(a.audio, "rb").read()
    req = urllib.request.Request(
        base + "/transcribe",
        data=data,
        headers={"Content-Type": "application/octet-stream"},
    )
    with urllib.request.urlopen(req, timeout=a.timeout) as r:
        status = r.status
        body = json.loads(r.read())
    ok &= check(status == 200, "POST /transcribe", f"HTTP {status}")
    text = body.get("text")
    ok &= check(
        isinstance(text, str) and bool(text.strip()),
        "non-empty transcript",
        repr(text),
    )
    ok &= check("language" in body, "language field", repr(body.get("language")))
    trace = body.get("trace") or {}
    if a.expect_model:
        ok &= check(
            trace.get("model") == a.expect_model,
            "trace model",
            str(trace.get("model")),
        )
    timing = trace.get("timing_ms") or {}
    ok &= check(
        isinstance(timing.get("whisper"), int),
        "whisper timing recorded",
        f"timing_ms={timing}",
    )
    if "speech_detected" in body:
        ok &= check(
            body["speech_detected"] is True, "silence gate: speech detected"
        )
        ok &= check(
            all(k in body for k in ("speech_ms", "total_ms", "segments")),
            "gate report fields",
            f"speech_ms={body.get('speech_ms')} "
            f"total_ms={body.get('total_ms')} "
            f"segments={len(body.get('segments') or [])}",
        )
    else:
        print("info: no gate report (silero backend off or unavailable)")

    if a.stream:
        if not a.audio_f32:
            check(False, "stream", "--stream needs --audio-f32")
            return 1
        ok &= run_stream(base, a.audio_f32, a.timeout)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
