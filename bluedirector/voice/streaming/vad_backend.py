"""The ``/stream`` VAD backend — real silero construction.

VADIterator keeps LSTM state, so each connection loads its own
(~2 MB) silero model; tests replace the whole callable through the
``vad=``/``stream_vad_factory`` seams instead of touching this.
"""

import logging

import numpy as np

from ..config import SAMPLE_RATE

logger = logging.getLogger(__name__)


def silero_vad_backend(cfg):
    """The per-stream VAD callable — None when the backend can't run.

    Returns ``win -> ({"start"|"end"} | None, speech_prob | None)``
    — VADIterator only surfaces the boundary dicts, so a probe on
    the model captures the per-window probability the
    ``vad_conf`` annotation averages.
    """
    try:
        import torch
        from silero_vad import VADIterator, load_silero_vad

        it = VADIterator(
            load_silero_vad(),
            threshold=cfg.threshold,
            sampling_rate=SAMPLE_RATE,
            min_silence_duration_ms=cfg.end_silence_ms,
            speech_pad_ms=cfg.pad_ms,
        )
        model = it.model
        last_prob = [None]

        class _ProbTap:
            def __call__(self, x, sr):
                out = model(x, sr)
                try:
                    last_prob[0] = float(out.item())
                except Exception:
                    last_prob[0] = None
                return out

            def reset_states(self):
                return model.reset_states()

            def __getattr__(self, name):
                return getattr(model, name)

        it.model = _ProbTap()

        def vad(win: "np.ndarray"):
            ev = it(
                torch.from_numpy(np.ascontiguousarray(win))
            )
            return ev, last_prob[0]

        return vad
    except Exception:
        logger.exception("stream: silero vad unavailable")
        return None
