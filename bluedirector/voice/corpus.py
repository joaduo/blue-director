"""STT corpus replay — score the shared STT service's silence gate and
transcription (punctuation included) against annotated real takes.

The corpus is a directory of takes captured through the live stack
(``save_recordings`` → ``recordings_dir``, see ``take_store``) and
annotated by hand. It lives outside this repo (audio is never
published); point the harness at it with ``--corpus`` or the
``STT_CORPUS_DIR`` env var. Layout, searched recursively:

- ``<take>.wav`` — the decoded 16 kHz take (satellite mic takes;
  director takes store only the ``*.upload.*`` blob — decoded locally
  at replay through the same ffmpeg decode the service uses, so a
  wav-less upload take replays too). ``--source raw`` forces the
  compressed blob when a wav sits next to it;
- ``<take>.expected.json`` — or one ``expected.json`` per directory
  holding a single take:
  ``{"speech_detected": bool, "reference_text": str}`` plus optional
  ``language``, ``prompt`` (override the replayed whisper prompt),
  ``max_wer`` and ``strict_punctuation``;
- ``<take>.json`` — the optional take_store sidecar; its ``stt.prompt``
  / ``stt.language_hint`` are replayed so the take is transcribed
  the way it was live.

The STT service app runs in-process (real silero gate + real
whisper, the local ``config.yaml`` ``stt`` block unless ``--config``
overrides it); each take is POSTed to ``/transcribe`` and scored:

- gate verdict — ``speech_detected`` vs the annotation, with the
  report fields present. A take the client shipped but the server
  judges as silence must come back ``speech_detected: false``,
  ``text: ""`` and no whisper run: that is the signal the clients
  count toward the hands-free silence budget;
- speech takes — WER (case/punctuation-insensitive) plus a
  punctuation-aware alignment listing every comma/period/question
  mark error.

    python -m bluedirector.voice.corpus --corpus ~/src/stt-corpus
"""

import argparse
import json
import os
import re
import sys
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np

CORPUS_ENV_VAR = "STT_CORPUS_DIR"
AUDIO_SUFFIXES = {".wav", ".ogg", ".webm", ".mp4", ".m4a", ".flac", ".mp3"}
REPORT_KEYS = ("speech_detected", "speech_ms", "total_ms", "segments")

# ---------------------------------------------------------------- text

_TOKEN_RE = re.compile(r"\w+(?:['’]\w+)*|[^\w\s]", re.UNICODE)


def tokenize(text: str) -> "list[str]":
    """Words (lowercased, NFC) and punctuation marks as separate
    tokens: ``"Hola, ¿qué tal?"`` → ``hola , ¿ qué tal ?``."""
    text = unicodedata.normalize("NFC", text or "").lower()
    return _TOKEN_RE.findall(text)


def is_punct(tok: str) -> bool:
    return not any(ch.isalnum() for ch in tok)


def words(text: str) -> "list[str]":
    return [t for t in tokenize(text) if not is_punct(t)]


def _align(ref: "list[str]", hyp: "list[str]", cross_cost: int = 1):
    """Levenshtein alignment → list of ``(op, ref_tok, hyp_tok)`` with
    op in ``= S D I``. ``cross_cost`` prices a word↔punctuation
    substitution (high = never pair them)."""
    n, m = len(ref), len(hyp)
    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        d[i][0] = i
    for j in range(1, m + 1):
        d[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if ref[i - 1] == hyp[j - 1]:
                sub = 0
            elif is_punct(ref[i - 1]) != is_punct(hyp[j - 1]):
                sub = cross_cost
            else:
                sub = 1
            d[i][j] = min(
                d[i - 1][j - 1] + sub, d[i - 1][j] + 1, d[i][j - 1] + 1
            )
    ops = []
    i, j = n, m
    while i or j:
        if i and j:
            same = ref[i - 1] == hyp[j - 1]
            if same:
                sub = 0
            elif is_punct(ref[i - 1]) != is_punct(hyp[j - 1]):
                sub = cross_cost
            else:
                sub = 1
            if d[i][j] == d[i - 1][j - 1] + sub:
                ops.append(("=" if same else "S", ref[i - 1], hyp[j - 1]))
                i, j = i - 1, j - 1
                continue
        if i and d[i][j] == d[i - 1][j] + 1:
            ops.append(("D", ref[i - 1], None))
            i -= 1
        else:
            ops.append(("I", None, hyp[j - 1]))
            j -= 1
    ops.reverse()
    return ops


def wer(reference: str, hypothesis: str) -> float:
    """Word error rate, case- and punctuation-insensitive. An empty
    reference scores 0 for an empty hypothesis, else 1."""
    ref, hyp = words(reference), words(hypothesis)
    if not ref:
        return 0.0 if not hyp else 1.0
    errors = sum(1 for op, *_ in _align(ref, hyp) if op != "=")
    return errors / len(ref)


@dataclass
class PunctDiff:
    #: Punctuation marks in the reference.
    ref_marks: int
    #: Human-readable errors: ``"hola [,→.]"`` (substituted),
    #: ``"bien [-.]"`` (missing), ``"vale [+,]"`` (spurious) — each
    #: anchored to the preceding word.
    errors: "list[str]" = field(default_factory=list)


def punct_diff(reference: str, hypothesis: str) -> PunctDiff:
    """Align word+punctuation token streams (words never pair with
    marks) and list every punctuation substitution/omission/insertion
    — word errors are WER's job and are ignored here."""
    ref, hyp = tokenize(reference), tokenize(hypothesis)
    ops = _align(ref, hyp, cross_cost=len(ref) + len(hyp) + 1)
    errors = []
    anchor = "^"
    for op, r, h in ops:
        tok = r if r is not None else h
        if not is_punct(tok):
            anchor = tok
            continue
        if op == "S" and is_punct(r) and is_punct(h):
            errors.append(f"{anchor} [{r}→{h}]")
        elif op == "D":
            errors.append(f"{anchor} [-{r}]")
        elif op == "I":
            errors.append(f"{anchor} [+{h}]")
    return PunctDiff(
        ref_marks=sum(1 for t in ref if is_punct(t)), errors=errors
    )


# ------------------------------------------------------------- corpus


@dataclass
class Entry:
    name: str
    audio: Path
    expected: Optional[dict] = None
    expected_path: Optional[Path] = None
    sidecar: Optional[dict] = None


def _load_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def discover(root: Path, source: str = "wav") -> "list[Entry]":
    """Every take under ``root`` with its annotation and sidecar.
    A take is either a decoded ``<stem>.wav`` or an upload-only
    ``<stem>.upload.<ext>`` blob (what the director stores as-is —
    decoded locally at replay). ``source="raw"`` prefers the
    ``*.upload.*`` blob when a wav sits next to it."""
    root = Path(root).expanduser()
    takes: "dict[tuple[Path, str], dict]" = {}
    for p in root.rglob("*.wav"):
        if ".upload." in p.name or p.name.startswith("."):
            continue
        takes[(p.parent, p.stem)] = {"wav": p, "blob": None}
    for p in root.rglob("*.upload.*"):
        if p.name.startswith(".") or p.suffix not in AUDIO_SUFFIXES:
            continue
        stem = p.name.split(".upload.", 1)[0]
        entry = takes.setdefault(
            (p.parent, stem), {"wav": None, "blob": None}
        )
        entry["blob"] = p
    per_dir: "dict[Path, int]" = {}
    for (parent, _stem) in takes:
        per_dir[parent] = per_dir.get(parent, 0) + 1
    entries = []
    for (parent, stem) in sorted(takes):
        take = takes[(parent, stem)]
        wav, blob = take["wav"], take["blob"]
        exp_path = parent / f"{stem}.expected.json"
        if not exp_path.exists():
            shared = parent / "expected.json"
            exp_path = (
                shared
                if shared.exists() and per_dir[parent] == 1
                else None
            )
        sidecar_path = parent / f"{stem}.json"
        audio = wav
        if audio is None or source == "raw":
            audio = blob or wav
        if audio is None:
            continue
        entries.append(
            Entry(
                name=str((parent / stem).relative_to(root)),
                audio=audio,
                expected=_load_json(exp_path) if exp_path else None,
                expected_path=exp_path,
                sidecar=(
                    _load_json(sidecar_path)
                    if sidecar_path.exists() else None
                ),
            )
        )
    return entries


# ------------------------------------------------------------- replay


@dataclass
class TakeResult:
    name: str
    annotated: bool
    expected_speech: Optional[bool] = None
    speech_detected: Optional[bool] = None
    report_ok: bool = False
    speech_ms: Optional[int] = None
    total_ms: Optional[int] = None
    segments: int = 0
    whisper_ran: Optional[bool] = None
    transcript: str = ""
    reference: str = ""
    wer: Optional[float] = None
    max_wer: Optional[float] = None
    punct_errors: "list[str]" = field(default_factory=list)
    punct_ref_marks: int = 0
    strict_punctuation: bool = False
    prompt: Optional[str] = None
    language: Optional[str] = None
    error: Optional[str] = None

    @property
    def gate_ok(self) -> Optional[bool]:
        if self.expected_speech is None:
            return None
        return self.speech_detected == self.expected_speech

    @property
    def silence_signal_ok(self) -> Optional[bool]:
        """Expected-silence take: the server's verdict must be
        usable as a silence take — explicit ``speech_detected:
        false``, empty text, whisper never ran."""
        if self.expected_speech is not False:
            return None
        return (
            self.speech_detected is False
            and self.transcript == ""
            and self.whisper_ran is False
        )

    @property
    def verdict(self) -> str:
        if self.error:
            return "ERROR"
        if not self.annotated:
            return "unannotated"
        if not self.report_ok:
            return "NO-REPORT"
        if self.gate_ok is False:
            return (
                "GATE-MISS" if self.expected_speech is False
                else "GATE-DROP"
            )
        if self.expected_speech is False:
            return "ok" if self.silence_signal_ok else "SILENCE-SIGNAL"
        if self.max_wer is not None and (self.wer or 0) > self.max_wer:
            return "WER"
        if self.strict_punctuation and self.punct_errors:
            return "PUNCT"
        return "ok"

    @property
    def failed(self) -> bool:
        return self.verdict not in ("ok", "unannotated")


def load_audio(path: Path) -> "np.ndarray":
    """16 kHz mono float32 — soundfile for a 16 kHz wav, else the
    shared ffmpeg decode (compressed blobs, other rates)."""
    from . import config

    if path.suffix == ".wav":
        import soundfile as sf

        audio, sr = sf.read(path, dtype="float32", always_2d=True)
        if sr == config.SAMPLE_RATE:
            return audio.mean(axis=1).astype(np.float32)
    from .decode import decode_f32

    out = decode_f32(path.read_bytes())
    if out is None:
        raise RuntimeError(f"could not decode {path}")
    return out


def _replay_params(entry: Entry, stt_cfg: dict, prompt_mode: str):
    """(prompt, language) to replay with: annotation > live sidecar
    trace > the configured base prompt / language."""
    from .stt import Transcriber

    exp = entry.expected or {}
    trace = (entry.sidecar or {}).get("stt") or {}
    language = (
        exp.get("language")
        or trace.get("language_hint")
        or (entry.sidecar or {}).get("language_hint")
        or stt_cfg.get("language")
        or None
    )
    if prompt_mode == "none":
        prompt = None
    elif "prompt" in exp:
        prompt = exp["prompt"] or None
    elif prompt_mode == "auto" and trace.get("prompt"):
        prompt = trace["prompt"]
    else:
        t = Transcriber({**stt_cfg, "enabled": False})
        prompt = t.base_prompt or None
    return prompt, language


def score(entry: Entry, payload: dict, prompt, language) -> TakeResult:
    exp = entry.expected
    res = TakeResult(
        name=entry.name,
        annotated=exp is not None and "speech_detected" in (exp or {}),
        prompt=prompt,
        language=language,
    )
    res.transcript = (payload.get("text") or "").strip()
    res.report_ok = all(k in payload for k in REPORT_KEYS)
    res.speech_detected = payload.get("speech_detected")
    res.speech_ms = payload.get("speech_ms")
    res.total_ms = payload.get("total_ms")
    res.segments = len(payload.get("segments") or [])
    timing = (payload.get("trace") or {}).get("timing_ms") or {}
    if "whisper" in timing:
        res.whisper_ran = timing["whisper"] is not None
    if not res.annotated:
        return res
    res.expected_speech = bool(exp["speech_detected"])
    res.reference = exp.get("reference_text") or ""
    res.max_wer = exp.get("max_wer")
    if res.max_wer is None and os.environ.get("STT_CORPUS_MAX_WER"):
        res.max_wer = float(os.environ["STT_CORPUS_MAX_WER"])
    res.strict_punctuation = bool(exp.get("strict_punctuation"))
    if res.expected_speech:
        res.wer = wer(res.reference, res.transcript)
        pd = punct_diff(res.reference, res.transcript)
        res.punct_errors = pd.errors
        res.punct_ref_marks = pd.ref_marks
    return res


class InProcessService:
    """The STT service FastAPI app booted in-process (lifespan runs:
    real silero gate + whisper) behind a TestClient. ``stt_cfg``
    replaces the config.yaml ``stt`` block the lifespan reads."""

    def __init__(self, stt_cfg: Optional[dict] = None) -> None:
        os.environ.setdefault("BLUEDIRECTOR_NO_AUTH", "1")
        from fastapi.testclient import TestClient
        from unittest import mock

        from . import stt_app
        from ..net_access import AuthGate

        self.stt_app = stt_app
        self._headers = {"Content-Type": "application/octet-stream"}
        for mw in stt_app.api.user_middleware:
            if mw.cls is AuthGate and mw.kwargs.get("tokens"):
                tok = mw.kwargs["tokens"][0]
                self._headers["Authorization"] = f"Bearer {tok}"
        self._patch = None
        if stt_cfg is not None:
            self._patch = mock.patch.object(
                stt_app.config, "load_config",
                return_value={"stt": stt_cfg},
            )
        self._tc = TestClient(stt_app.api)

    def __enter__(self):
        if self._patch is not None:
            self._patch.start()
        self.client = self._tc.__enter__()
        return self

    def __exit__(self, *exc):
        try:
            self._tc.__exit__(*exc)
        finally:
            if self._patch is not None:
                self._patch.stop()

    def transcribe(self, audio, language=None, prompt=None) -> dict:
        params = {}
        if language:
            params["language"] = language
        if prompt:
            params["prompt"] = prompt
        r = self.client.post(
            "/transcribe",
            content=np.asarray(audio, dtype=np.float32).tobytes(),
            params=params,
            headers=self._headers,
        )
        r.raise_for_status()
        return r.json()


def stt_config(config_path: Optional[Path] = None) -> dict:
    """The ``stt`` block to replay with: ``--config`` file, else the
    live config.yaml."""
    from . import config

    if config_path is not None:
        import yaml

        data = yaml.safe_load(Path(config_path).read_text()) or {}
    else:
        data = config.load_config() or {}
    return dict(data.get("stt") or {})


def replay(
    entries: "list[Entry]",
    service: InProcessService,
    stt_cfg: dict,
    prompt_mode: str = "auto",
) -> "list[TakeResult]":
    results = []
    for entry in entries:
        prompt, language = _replay_params(entry, stt_cfg, prompt_mode)
        try:
            payload = service.transcribe(
                load_audio(entry.audio), language=language, prompt=prompt
            )
        except Exception as e:
            results.append(
                TakeResult(
                    name=entry.name,
                    annotated=entry.expected is not None,
                    error=repr(e),
                )
            )
            continue
        results.append(score(entry, payload, prompt, language))
    return results


# ------------------------------------------------------------- report


def _clip(s: str, n: int) -> str:
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def summary_table(results: "list[TakeResult]") -> str:
    """Fixed-width per-take table + totals: gate verdict, speech /
    total ms, WER, punctuation errors, transcript."""
    head = (
        f"{'take':<28} {'verdict':<14} {'exp':>3} {'got':>3} "
        f"{'speech/total ms':>16} {'WER':>5} {'punct':>6}  transcript"
    )
    lines = [head, "-" * len(head)]

    def yn(v):
        return "-" if v is None else ("Y" if v else "N")

    for r in results:
        ms = (
            f"{r.speech_ms}/{r.total_ms}"
            if r.total_ms is not None else "-"
        )
        w = f"{r.wer:.2f}" if r.wer is not None else "-"
        p = (
            f"{len(r.punct_errors)}/{r.punct_ref_marks}"
            if r.expected_speech else "-"
        )
        lines.append(
            f"{_clip(r.name, 28):<28} {r.verdict:<14} "
            f"{yn(r.expected_speech):>3} {yn(r.speech_detected):>3} "
            f"{ms:>16} {w:>5} {p:>6}  "
            f"{_clip(r.error or r.transcript, 60)!s}"
        )
        if r.expected_speech and r.reference and r.wer:
            lines.append(f"{'':<28}   ref: {_clip(r.reference, 90)}")
        if r.punct_errors:
            lines.append(
                f"{'':<28}   punct: "
                + _clip("  ".join(r.punct_errors), 100)
            )
    annotated = [r for r in results if r.annotated and not r.error]
    silence = [r for r in annotated if r.expected_speech is False]
    speech = [r for r in annotated if r.expected_speech]
    miss = sum(1 for r in silence if r.gate_ok is False)
    drop = sum(1 for r in speech if r.gate_ok is False)
    wers = [r.wer for r in speech if r.wer is not None]
    marks = sum(r.punct_ref_marks for r in speech)
    perr = sum(len(r.punct_errors) for r in speech)
    lines.append("-" * len(head))
    lines.append(
        f"takes {len(results)} (annotated {len(annotated)}, "
        f"errors {sum(1 for r in results if r.error)}) | "
        f"silence {len(silence)}: gate-miss {miss} | "
        f"speech {len(speech)}: gate-drop {drop}, "
        f"mean WER {np.mean(wers) if wers else 0:.3f}, "
        f"punct errors {perr}/{marks}"
    )
    return "\n".join(lines)


def results_json(results: "list[TakeResult]") -> "list[dict]":
    out = []
    for r in results:
        d = asdict(r)
        d.update(
            verdict=r.verdict,
            gate_ok=r.gate_ok,
            silence_signal_ok=r.silence_signal_ok,
        )
        out.append(d)
    return out


def corpus_dir(arg: Optional[str] = None) -> Optional[Path]:
    spec = arg or os.environ.get(CORPUS_ENV_VAR)
    return Path(spec).expanduser() if spec else None


def main(argv: "Optional[list[str]]" = None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m bluedirector.voice.corpus",
        description=(
            "Replay an annotated STT corpus against the in-process STT "
            "service: silence-gate verdicts, WER and punctuation."
        ),
    )
    ap.add_argument(
        "--corpus", help=f"corpus directory (default ${CORPUS_ENV_VAR})"
    )
    ap.add_argument(
        "--config",
        type=Path,
        help="YAML whose `stt` block configures the service "
        "(default: the live config.yaml)",
    )
    ap.add_argument(
        "--source",
        choices=("wav", "raw"),
        default="wav",
        help="replay the decoded wav (default) or the raw uploaded "
        "blob through ffmpeg",
    )
    ap.add_argument(
        "--prompt-mode",
        choices=("auto", "base", "none"),
        default="auto",
        help="whisper prompt: auto = the take's live prompt from its "
        "sidecar, else the configured base prompt; base = always the "
        "base; none = no prompt",
    )
    ap.add_argument("--json", type=Path, help="write per-take results")
    ap.add_argument(
        "-k", dest="filter", help="only takes whose name contains this"
    )
    args = ap.parse_args(argv)

    root = corpus_dir(args.corpus)
    if root is None or not root.is_dir():
        ap.error(
            f"corpus directory not found — pass --corpus or set "
            f"{CORPUS_ENV_VAR}"
        )
    entries = discover(root, source=args.source)
    if args.filter:
        entries = [e for e in entries if args.filter in e.name]
    if not entries:
        print(f"no takes under {root}", file=sys.stderr)
        return 2
    cfg = stt_config(args.config)
    with InProcessService(cfg) as svc:
        results = replay(entries, svc, cfg, prompt_mode=args.prompt_mode)
    print(summary_table(results))
    if args.json:
        args.json.write_text(
            json.dumps(results_json(results), indent=2, ensure_ascii=False)
            + "\n"
        )
    return 1 if any(r.failed for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
