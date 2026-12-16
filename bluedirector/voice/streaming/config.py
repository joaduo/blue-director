"""``/stream`` settings — ``STREAM_FIELDS``/``StreamConfig``.

The ``stt.stream_*`` config.yaml keys plus the validation metadata
the service's ``GET``/``PATCH /settings`` endpoints (in
``stt_settings.py``) share: one table drives ``StreamConfig`` parsing,
patch validation and ``POST /settings/save``.
"""


def _positive(v) -> bool:
    return v > 0


def _non_negative(v) -> bool:
    return v >= 0


def _unit_open(v) -> bool:
    return 0 < v < 1


#: The live-tunable ``/stream`` settings (``GET``/``PATCH
#: /settings``): API name -> (StreamConfig attr, ``stt.*`` config
#: key, type, default, range check, range text). The single source for
#: StreamConfig parsing, settings validation and ``POST
#: /settings/save``.
STREAM_FIELDS = {
    "threshold": (
        "threshold", "stream_threshold", float, 0.5, _unit_open,
        "between 0 and 1 (exclusive)",
    ),
    "min_silence_ms": (
        "end_silence_ms", "stream_min_silence_ms", int, 500, _positive,
        "> 0",
    ),
    "pad_ms": (
        "pad_ms", "stream_pad_ms", int, 200, _non_negative, ">= 0",
    ),
    "min_speech_ms": (
        "min_speech_ms", "stream_min_speech_ms", int, 250,
        _non_negative, ">= 0",
    ),
    "max_utterance_s": (
        "max_utterance_s", "stream_max_utterance_s", float, 30.0,
        _positive, "> 0",
    ),
    "partial_min_s": (
        "partial_min_s", "stream_partial_min_s", float, 0.5,
        _non_negative, ">= 0",
    ),
    "partial_interval_s": (
        "partial_interval_s", "stream_partial_interval_s", float, 1.0,
        _positive, "> 0",
    ),
    "word_timestamps": (
        "word_timestamps", "stream_word_timestamps", bool, True, None,
        "",
    ),
}


class StreamConfig:
    """Tunables for the ``/stream`` endpoint — ``stt.stream_*``
    config.yaml keys (service-side, like ``idle_timeout_s``); see
    ``STREAM_FIELDS``.

    - ``threshold``: silero speech-probability cutoff.
    - ``end_silence_ms`` / ``pad_ms``: VADIterator closes an utterance
      after ~end_silence + pad of continuous silence; the pad also
      seeds each utterance with that much audio before the start.
    - ``word_timestamps``: word-level timings cost a DTW pass per
      transcription — the annotations' words[]/wps need them.

    Each ``/stream`` connection snapshots it, so a live edit (``PATCH
    /settings``) applies to the NEXT connection only."""

    def __init__(self, cfg: dict) -> None:
        for attr, key, typ, default, _check, _rng in (
            STREAM_FIELDS.values()
        ):
            v = cfg.get(key)
            setattr(self, attr, typ(default if v is None else v))

    def as_settings(self) -> dict:
        return {
            name: getattr(self, spec[0])
            for name, spec in STREAM_FIELDS.items()
        }
