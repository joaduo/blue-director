"""Unit tests for reply language detection — the lingua-py helper
the secretary uses to stamp `lang` on reply bus events
(`agent_message`/`message_end`) so clients pick the right TTS
voice/locale.

Run: uv run python -m unittest discover -s tests -v
"""

import unittest

from bluedirector.voice.lang_detect import (
    UND,
    LanguageDetector,
)

#: Real-reply-shaped corpus: (text, expected iso-639-1). Runs against
#: an en+es allowlist — the subset is what keeps very short replies
#: accurate (over the full language set single words drift).
REPLY_CORPUS = [
    ("Sure, I've deployed the new build to staging and the tests are all passing now.", "en"),
    ("I found three bugs in the parser and fixed two of them already.", "en"),
    ("Claro, ya subí la nueva versión al servidor y todas las pruebas pasan.", "es"),
    ("La reunión quedó para mañana a las diez de la mañana, ¿te viene bien?", "es"),
    # code-switched — majority language wins
    ("I pushed the fix, pero queda pendiente el deploy.", "en"),
    ("Bueno, the tests are green así que ya puedes mergear.", "es"),
    # very short
    ("Done.", "en"),
    ("Yes, go ahead.", "en"),
    ("On it.", "en"),
    ("Listo.", "es"),
    ("Sí, dale.", "es"),
    ("Buenos días.", "es"),
]


class LanguageDetectorTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.det = LanguageDetector({"languages": ["en", "es"]})

    def test_reply_corpus(self):
        for text, expected in REPLY_CORPUS:
            with self.subTest(text=text):
                self.assertEqual(self.det.detect(text), expected)

    def test_empty_and_symbolic(self):
        for text in ("", "   ", "...", None):
            with self.subTest(text=text):
                self.assertEqual(self.det.detect(text), UND)

    def test_disabled_returns_none(self):
        det = LanguageDetector({"enabled": False})
        self.assertIsNone(det.detect("Claro, ya subí la versión."))

    def test_configure_swaps_subset(self):
        det = LanguageDetector({"languages": ["en", "es"]})
        det.configure({"languages": ["fr"]})
        self.assertEqual(
            det.detect("The tests are all passing now."), "fr"
        )
        det.configure({"languages": ["en", "es"]})
        self.assertEqual(
            det.detect("The tests are all passing now."), "en"
        )

    def test_single_language_subset_is_constant(self):
        det = LanguageDetector({"languages": ["es"]})
        self.assertEqual(det.detect("anything at all"), "es")
        self.assertEqual(det.detect(""), UND)

    def test_unknown_codes_fall_back(self):
        det = LanguageDetector({"languages": ["xx", "yy"]})
        # All-unknown subset degrades to the all-languages detector.
        self.assertEqual(
            det.detect("La reunión quedó para mañana a las diez."), "es"
        )


if __name__ == "__main__":
    unittest.main()
