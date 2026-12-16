"""Per-turn stage timestamps; one `latency:` log line per turn."""

import logging
import time

logger = logging.getLogger(__name__)


class Latency:
    """Per-turn stage timestamps; one `latency:` log line per turn."""

    def __init__(self) -> None:
        self._marks: "dict[str, float]" = {}

    def clear(self) -> None:
        self._marks.clear()

    def mark(self, name: str) -> None:
        self._marks[name] = time.monotonic()

    def mark_once(self, name: str) -> bool:
        if name in self._marks:
            return False
        self.mark(name)
        return True

    def report(self) -> None:
        m = self._marks
        if "turn_end" not in m or "tts_first_audio" not in m:
            return
        stt_end = m.get("stt_done", m["turn_end"])
        llm_first = m.get("llm_first_token", stt_end)
        logger.info(
            "latency: stt=%.2fs llm_ttfb=%.2fs tts_first_audio=%.2fs "
            "total=%.2fs",
            stt_end - m["turn_end"],
            llm_first - stt_end,
            m["tts_first_audio"] - llm_first,
            m["tts_first_audio"] - m["turn_end"],
        )
