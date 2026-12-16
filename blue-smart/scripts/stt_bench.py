#!/usr/bin/env python3
"""Run STT engines on the phone over adb and summarize the results.

Requires a debug build of BlueSmart Lab installed on a device reachable by adb.
Uses only the Python standard library.

Examples:
    scripts/stt_bench.py --diagnostics
    scripts/stt_bench.py --corpus corpus/ --engines all --languages es-ES,en-US
    scripts/stt_bench.py --files rec_20261114_093149.wav --engines android-ondevice
    scripts/stt_bench.py --live 8 --engines android-google --languages es-US   # phone unlocked, someone speaks

Corpus: a directory of *.wav files, optionally with a reference transcript
next to each one (same name, .txt) to compute the word error rate (WER).

Results: sidecar JSONs are pulled to out/<timestamp>/ and summary.csv has one
row per attempt made by this run.
"""

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

PKG = "com.bluesmart.lab"
RECEIVER = f"{PKG}/.stt.SttAutomationReceiver"
ACTIVITY = f"{PKG}/.MainActivity"
ACTION = f"{PKG}.action."
DEVICE_DIR = f"/sdcard/Android/data/{PKG}/files/recordings"
DIAG_DIR = f"/sdcard/Android/data/{PKG}/files/stt"
LOG_TAG = "BlueSmartStt"
ENGINES = ["android-google", "android-ondevice", "mlkit"]


def adb(args, serial=None, check=True, capture=True):
    cmd = ["adb"] + (["-s", serial] if serial else []) + args
    res = subprocess.run(cmd, capture_output=capture, text=True)
    if check and res.returncode != 0:
        sys.exit(f"adb failed: {' '.join(cmd)}\n{res.stderr}")
    return res.stdout if capture else ""


def ensure_app_running(serial):
    """MIUI blocks broadcasts from starting the process: launch the activity first."""
    if adb(["shell", "pidof", PKG], serial, check=False).strip():
        return
    print("starting the app…")
    adb(["shell", "am", "start", "-n", ACTIVITY], serial)
    for _ in range(20):
        time.sleep(0.5)
        if adb(["shell", "pidof", PKG], serial, check=False).strip():
            time.sleep(2)  # let onCreate finish
            return
    sys.exit("the app process did not start")


def extras(**kw):
    out = []
    for k, v in kw.items():
        if v is None:
            continue
        if isinstance(v, int):
            out += ["--ei", k, str(v)]
        else:
            out += ["--es", k, str(v)]
    return out


def send(action, serial, live=False, **kw):
    if live:
        # Live mic needs the app in the foreground: go through the activity.
        adb(["shell", "am", "start", "-n", ACTIVITY, "-a", ACTION + action] + extras(**kw), serial)
    else:
        ensure_app_running(serial)
        adb(["shell", "am", "broadcast", "-n", RECEIVER, "-a", ACTION + action] + extras(**kw), serial)


def wait_done(run_id, serial, timeout):
    """Polls logcat for STT_DONE of run_id; returns (done_json, result_jsons)."""
    deadline = time.time() + timeout
    pattern = re.compile(r"(STT_\w+) (\{.*\})\s*$")
    while time.time() < deadline:
        time.sleep(1.5)
        out = adb(["logcat", "-d", "-s", f"{LOG_TAG}:I"], serial, check=False)
        results, done = [], None
        for line in out.splitlines():
            m = pattern.search(line)
            if not m:
                continue
            try:
                payload = json.loads(m.group(2))
            except json.JSONDecodeError:
                continue
            if payload.get("runId") != run_id:
                continue
            if m.group(1) == "STT_RESULT":
                results.append(payload)
            elif m.group(1) == "STT_DONE":
                done = payload
        if done is not None:
            return done, results
    return None, []


def normalize(text):
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^\w\s]", " ", text).split()


def wer(ref, hyp):
    r, h = normalize(ref), normalize(hyp)
    if not r:
        return None
    d = list(range(len(h) + 1))
    for i in range(1, len(r) + 1):
        prev, d[0] = d[0], i
        for j in range(1, len(h) + 1):
            cur = min(d[j] + 1, d[j - 1] + 1, prev + (r[i - 1] != h[j - 1]))
            prev, d[j] = d[j], cur
    return d[len(h)] / len(r)


def device_files(serial):
    out = adb(["shell", "ls", DEVICE_DIR], serial, check=False)
    return set(out.split())


def push_corpus(corpus, serial):
    present = device_files(serial)
    wavs = sorted(corpus.glob("*.wav"))
    if not wavs:
        sys.exit(f"no .wav files in {corpus}")
    for wav in wavs:
        if wav.name not in present:
            print(f"push {wav.name}")
            adb(["push", str(wav), f"{DEVICE_DIR}/{wav.name}"], serial)
    return wavs


def run_diagnostics(serial, out_dir, timeout):
    run_id = "diag-" + datetime.now().strftime("%H%M%S")
    send("STT_DIAGNOSTICS", serial, runId=run_id)
    done, _ = wait_done(run_id, serial, timeout)
    if done is None:
        sys.exit("diagnostics timed out")
    local = out_dir / f"diagnostics-{run_id}.json"
    adb(["pull", f"{DIAG_DIR}/diagnostics-{run_id}.json", str(local)], serial)
    diag = json.loads(local.read_text())
    for engine, info in diag.items():
        if not isinstance(info, dict):
            continue
        langs = info.pop("languages", [])
        installed = [l["tag"] for l in langs if l.get("status") == "installed"]
        print(f"\n== {engine}")
        for k, v in info.items():
            print(f"  {k}: {v}")
        print(f"  languages: {len(langs)} ({len(installed)} installed: {', '.join(installed) or '-'})")
    print(f"\nsaved {local}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--serial", help="adb device serial")
    p.add_argument("--diagnostics", action="store_true", help="print engine diagnostics and exit")
    p.add_argument("--corpus", type=Path, help="directory with .wav (+ .txt references) to push and run")
    p.add_argument("--files", help="comma-separated WAV names already on the phone")
    p.add_argument("--live", type=int, metavar="SECONDS", help="live phone-mic session of N seconds")
    p.add_argument("--engines", default="all", help="all or comma-separated: " + ",".join(ENGINES))
    p.add_argument("--languages", help="comma-separated BCP-47 tags (default: the app's saved choice)")
    p.add_argument("--options", help='JSON options, e.g. \'{"maxResults":3,"pace":"fast"}\'')
    p.add_argument("--out", type=Path, default=Path("out"), help="output directory (default: out/)")
    p.add_argument("--timeout", type=int, default=600, help="seconds to wait per run")
    a = p.parse_args()

    if not shutil.which("adb"):
        sys.exit("adb not found in PATH")
    out_dir = a.out / datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)

    if a.diagnostics:
        run_diagnostics(a.serial, out_dir, a.timeout)
        return

    engines = ENGINES if a.engines == "all" else [e.strip() for e in a.engines.split(",")]
    references = {}
    if a.corpus:
        names = [w.name for w in push_corpus(a.corpus, a.serial)]
        for name in names:
            txt = a.corpus / (Path(name).stem + ".txt")
            if txt.exists():
                references[name] = txt.read_text().strip()
    elif a.files:
        names = [f.strip() for f in a.files.split(",") if f.strip()]
        missing = set(names) - device_files(a.serial)
        if missing:
            sys.exit(f"not on the phone: {', '.join(sorted(missing))}")
    elif a.live:
        names = [None]
    else:
        sys.exit("give --corpus, --files, --live or --diagnostics")

    session = datetime.now().strftime("%H%M%S")
    run_ids, results = [], []
    for i, name in enumerate(names):
        for engine in engines:
            run_id = f"bench-{session}-{i}-{engine}"
            run_ids.append(run_id)
            print(f"{name or 'live'} × {engine} …", end=" ", flush=True)
            started = time.time()
            if name is None:
                send("STT_RUN", a.serial, live=True, engine=engine, source="phone-mic", seconds=a.live,
                     languages=a.languages, options=a.options, runId=run_id)
            else:
                send("STT_RUN", a.serial, engine=engine, file=name,
                     languages=a.languages, options=a.options, runId=run_id)
            done, res = wait_done(run_id, a.serial, a.timeout)
            if done is None:
                print("TIMEOUT")
                continue
            results += res
            errs = done.get("errors") or []
            print(f"{len(res)} attempt(s) in {time.time() - started:.1f}s" + (f", errors: {errs}" if errs else ""))

    # Pull every sidecar touched by this run.
    sidecars = sorted({r["sidecar"] for r in results if r.get("sidecar")})
    rows = []
    for sc in sidecars:
        local = out_dir / sc
        adb(["pull", f"{DEVICE_DIR}/{sc}", str(local)], a.serial)
        data = json.loads(local.read_text())
        audio = (data.get("audio") or {}).get("file")
        for att in data.get("attempts", []):
            if att.get("runId") not in run_ids:
                continue
            res, m = att.get("result") or {}, att.get("metrics") or {}
            alts = res.get("alternatives") or []
            ref = references.get(audio)
            rows.append({
                "file": audio,
                "engine": att.get("engine"),
                "mode": att.get("mode"),
                "audio": att.get("audio"),
                "languages": ",".join(att.get("languages") or []),
                "detected": att.get("detectedLanguage"),
                "text": res.get("text"),
                "confidence": alts[0].get("confidence") if alts else None,
                "finalAfterEndMs": m.get("finalAfterEndMs"),
                "firstPartialMs": m.get("firstPartialMs"),
                "audioMs": m.get("audioMs"),
                "rtf": m.get("rtf"),
                "wer": None if ref is None or att.get("error") else round(wer(ref, res.get("text") or ""), 3),
                "error": (att.get("error") or {}).get("code"),
                "runId": att.get("runId"),
            })
    summary = out_dir / "summary.csv"
    if rows:
        with summary.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print(f"\n{len(rows)} attempt(s) → {summary}")
        for r in rows:
            score = f"WER {r['wer']}" if r["wer"] is not None else ""
            print(f"  {r['file'] or 'live'} | {r['engine']} {r['languages']} | "
                  f"{r['error'] or ''}{r['text'] or ''!r:.60} | final−end {r['finalAfterEndMs']} ms {score}")
    else:
        print("no attempts recorded")


if __name__ == "__main__":
    main()
