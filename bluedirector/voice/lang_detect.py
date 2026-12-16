"""Reply language detection — lingua-py, one ISO 639-1 code per
reply text. The director runs it once per reply and stamps ``lang``
on the reply's bus events (``agent_message``/``message_end``) so
every client — Android, web, HUD — can pick the right TTS
voice/locale; the voice pipeline reads it back for its own local
rendering.

Evaluated against pycld3 on a corpus of real reply shapes (en, es,
code-switched, very short): pycld3 needs a protoc toolchain at
install time and is weaker on short texts, so lingua-py won. The
``languages`` allowlist is what keeps short replies accurate — over
the full ~75-language set single-word replies drift to random near
matches.
"""

import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)

#: ISO 639-2/639-3 "undetermined" — lingua's can't-tell answer.
UND = "und"


class _Fixed:
    """Single-language subset — detection is a constant, no models."""

    def __init__(self, language) -> None:
        self._language = language

    def detect_language_of(self, text: str):
        return self._language if (text or "").strip() else None


def _build(codes: "Optional[frozenset[str]]"):
    """Build the lingua detector for an ISO 639-1 allowlist (None =
    all languages). Loads the ngram models — seconds of work, so it
    only ever runs on first use or a subset change."""
    from lingua import IsoCode639_1, Language, LanguageDetectorBuilder

    if not codes:
        return LanguageDetectorBuilder.from_all_languages().build()
    iso = []
    for c in sorted(codes):
        try:
            iso.append(IsoCode639_1[c.upper()])
        except KeyError:
            logger.warning(
                "unknown language_detection language %r — ignored", c
            )
    if not iso:
        return LanguageDetectorBuilder.from_all_languages().build()
    if len(iso) == 1:
        # lingua compares >= 2 languages; one entry is a constant.
        return _Fixed(Language.from_iso_code_639_1(iso[0]))
    return LanguageDetectorBuilder.from_iso_codes_639_1(*iso).build()


class LanguageDetector:
    """Configured, lazily-built lingua detector — thread-safe.

    ``configure`` hot-swaps the policy; the lingua model set rebuilds
    on the next ``detect`` only when the subset changed (model
    loading is the expensive part — never per call).
    """

    def __init__(self, cfg: Optional[dict] = None) -> None:
        self._lock = threading.Lock()
        self.enabled = True
        self._codes: "Optional[frozenset[str]]" = None
        self._detector = None
        self._detector_codes: "Optional[frozenset[str]]" = None
        if cfg is not None:
            self.configure(cfg)

    def configure(self, cfg: Optional[dict]) -> None:
        """Apply a ``tts.language_detection``-shaped block —
        ``{enabled: bool, languages: [iso-639-1, ...]}``; an unset or
        empty ``languages`` detects over lingua's full set."""
        cfg = cfg or {}
        codes = cfg.get("languages")
        codes = (
            frozenset(str(c).lower() for c in codes) if codes else None
        )
        with self._lock:
            self.enabled = bool(cfg.get("enabled", True))
            if codes != self._codes:
                self._codes = codes
                self._detector = None  # rebuild on next detect

    def detect(self, text: str) -> Optional[str]:
        """ISO 639-1 code for the reply — ``UND`` when lingua can't
        tell (empty/symbolic input), None while disabled (callers
        leave ``lang`` off the payload)."""
        if not self.enabled:
            return None
        lang = self._get().detect_language_of(text or "")
        return lang.iso_code_639_1.name.lower() if lang is not None else UND

    def _get(self):
        with self._lock:
            if self._detector is None:
                self._detector = _build(self._codes)
                self._detector_codes = self._codes
            return self._detector
