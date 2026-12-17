<!-- project: blue-director -->
<!-- status: completed -->

# STT: expose tunable mlx-whisper decode params with anti-hallucination defaults

# Goal

Reduce Whisper large-v3-turbo hallucinations in the shared STT service by exposing mlx-whisper's existing decode parameters as `stt.whisper_*` config keys — with NEW DEFAULTS tuned against our hallucination profile, not just pass-throughs. No new dependencies. `condition_on_previous_text` stays ON (punctuation/context quality is preferred over hallucination suppression via context removal).

Scope: Layer 1 ONLY — config plumbing + tuned defaults. The segment-verification layer (word timestamps + speech-interval cross-check) is a separate plan.

Context: `WhisperEngine._engine_transcribe`/`transcribe_result` (bluedirector/voice/whisper_engine.py) call `mlx_whisper.transcribe` with only `language`, `initial_prompt`, `word_timestamps`. All decode knobs sit at mlx-whisper 0.4.3 defaults. The Silero VAD gate (bluedirector/voice/speech_filter.py) already strips silence before Whisper.

# New config keys and proposed defaults

All under `stt.` in config.yaml, applied to BOTH the batch `/transcribe` path (stt_batch.py) and the stream worker (streaming/worker.py). Defaults below are the tuned values — chosen to be stricter than mlx-whisper's on the failure modes we actually see (repeat loops, subscription/filler phrases, wrong-language fragments), while staying conservative on quiet real speech.

1. `stt.whisper_no_speech_threshold` — default **0.7** (mlx-whisper: 0.6)
   Segment skipped as silent when no_speech_prob > threshold AND avg_logprob < logprob_threshold. Modest raise: our VAD already removed true silence, so borderline no-speech scores here are more likely hallucination-adjacent.

2. `stt.whisper_logprob_threshold` — default **-1.2** (mlx-whisper: -1.0)
   Lowering makes the no-speech skip EASIER to trigger (a segment is kept only if avg_logprob > this). Catches low-confidence hallucinated segments that currently slip through.

3. `stt.whisper_compression_threshold` — default **2.0** (mlx-whisper: 2.4)
   Repeat-loop hallucinations compress badly; 2.0 catches them earlier while normal bilingual speech stays well under.

4. `stt.whisper_hallucination_silence_threshold` — default **1.5** seconds (mlx-whisper: off)
   OpenAI PR #1838 heuristic: when word_timestamps=True, skip silent gaps >N s after a probable hallucination. REQUIRES word_timestamps=True — enable it for the batch path too (batch takes are not latency-critical; the DTW cost is acceptable there). Stream already supports word_timestamps via StreamConfig.

5. `stt.whisper_condition_on_previous_text` — default **true** (unchanged)
   Exposed for A/B experiments only. Disabling would break the 30s-window text inheritance that keeps punctuation/casing/names consistent — explicitly NOT the default. Note: cross-utterance context in /stream flows through `initial_prompt` (finals_tail in worker.py `_full_prompt`), unaffected by this flag.

6. `stt.whisper_temperature` — default **null** (= mlx-whisper's (0.0,...,1.0) failure-fallback tuple)
   Exposed for experiments; fallback-on-failure behavior unchanged.

# Plumbing

- `WhisperEngine` builds the decode-params dict once from `stt.*` config and passes the kwargs through `transcribe`/`transcribe_result` to `mlx_whisper.transcribe`. Batch and stream share the same dict; per-path divergence (e.g. word_timestamps) stays where it already lives (StreamConfig / endpoint args).
- `stt_batch._trace` `params` block records the effective decode params so saved takes stay reproducible.
- Config example: add the six keys with the tuned defaults + one-line comments to `docs/config.example.yaml`; update the voice STT doc per AGENTS.md §8/§12.
- Config parsing/coercion follows the existing `stt.*` pattern (SpeechFilter/StreamConfig style: env override optional, sane fallback).

# NOT in scope

- decode_options (`task`, `beam_size`, `best_of`, `patience`, `suppress_tokens`, `without_timestamps`, `max_initial_timestamp`, etc.): greedy decoding makes most of them no-ops or risky; revisit only if tuning stalls.
- Segment verification / post-filter layer — separate plan.
- Alternative engines (SenseVoice MLX etc.) — separate plan.

# Verification

- Unit tests: config parsing/coercion for the new keys; assert `mlx_whisper.transcribe` receives the expected kwargs (mock the engine call).
- Manual A/B on real takes that hallucinated: same audio through /transcribe before vs after; compare text + trace. `trace` records effective params per take.
- If a default proves too aggressive (quiet speech dropped), tune the single key — no code change needed, that is the point of the config surface.

