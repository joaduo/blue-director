package com.bluesmart.recorder.tts

import android.speech.tts.TextToSpeech
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** The reply-language mapping and the setLanguage fallback classification. */
class TtsControllerTest {

    @Test fun langCodeKeepsIsoCodes() {
        assertEquals("es", TtsController.langCode("es"))
        assertEquals("en", TtsController.langCode("EN"))
        assertEquals("pt", TtsController.langCode(" pt "))
    }

    @Test fun langCodeDropsUndAbsentAndJunk() {
        assertNull(TtsController.langCode(null))
        assertNull(TtsController.langCode(""))
        assertNull(TtsController.langCode("und"))
        assertNull(TtsController.langCode("x"))
        assertNull(TtsController.langCode("en-us"))
        assertNull(TtsController.langCode("123"))
    }

    @Test fun languageSetRejectsMissingAndUnsupported() {
        assertFalse(TtsController.languageSet(TextToSpeech.LANG_MISSING_DATA))
        assertFalse(TtsController.languageSet(TextToSpeech.LANG_NOT_SUPPORTED))
        assertTrue(TtsController.languageSet(TextToSpeech.LANG_AVAILABLE))
        assertTrue(TtsController.languageSet(TextToSpeech.LANG_COUNTRY_AVAILABLE))
        assertTrue(TtsController.languageSet(TextToSpeech.LANG_COUNTRY_VAR_AVAILABLE))
    }

    private val voices = listOf(
        VoicePick("es-net", "es", networkRequired = true),
        VoicePick("es-off", "es", networkRequired = false),
        VoicePick("es-off-2", "es", networkRequired = false),
        VoicePick("en-off", "en", networkRequired = false),
        VoicePick("pt-net", "pt", networkRequired = true),
    )

    @Test fun mappedVoiceWins() {
        assertEquals("pt-net", TtsController.pickVoice(voices, "es", "pt-net"))
    }

    @Test fun unknownMappedVoiceFallsBackToAutomatic() {
        assertEquals("es-off", TtsController.pickVoice(voices, "es", "uninstalled"))
    }

    @Test fun automaticPrefersOffline() {
        assertEquals("es-off", TtsController.pickVoice(voices, "es", null))
    }

    @Test fun automaticTakesANetworkVoiceOverNothing() {
        assertEquals("pt-net", TtsController.pickVoice(voices, "pt", null))
    }

    @Test fun absentOrUndetectedLangPicksNothing() {
        assertNull(TtsController.pickVoice(voices, null, null))
        assertNull(TtsController.pickVoice(voices, "und", null))
        assertNull(TtsController.pickVoice(voices, "de", null))
    }
}
