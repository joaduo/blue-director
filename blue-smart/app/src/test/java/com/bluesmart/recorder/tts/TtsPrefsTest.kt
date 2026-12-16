package com.bluesmart.recorder.tts

import com.bluesmart.recorder.FakeSharedPreferences
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** The per-language voice map and its legacy single-pick interplay. */
class TtsPrefsTest {

    @Test
    fun voiceMapRoundTrips() {
        val prefs = TtsPrefs.of(FakeSharedPreferences())
        assertEquals(emptyMap<String, String>(), prefs.voices)
        prefs.setVoiceFor("es", "es-voice")
        prefs.setVoiceFor("fr", "fr-voice")
        assertEquals(mapOf("es" to "es-voice", "fr" to "fr-voice"), prefs.voices)
    }

    @Test
    fun setVoiceForNullResetsToAutomatic() {
        val prefs = TtsPrefs.of(FakeSharedPreferences())
        prefs.setVoiceFor("es", "es-voice")
        prefs.setVoiceFor("es", null)
        assertEquals(emptyMap<String, String>(), prefs.voices)
    }

    @Test
    fun touchingTheMapRetiresTheLegacyPick() {
        val prefs = TtsPrefs.of(FakeSharedPreferences())
        prefs.voice = "old-voice"
        prefs.setVoiceFor("es", "es-voice")
        assertNull(prefs.voice)
        assertEquals(mapOf("es" to "es-voice"), prefs.voices)
    }

    @Test
    fun corruptMapJsonReadsAsEmpty() {
        val backing = FakeSharedPreferences()
        backing.edit().putString("tts_voices", "{not json").apply()
        assertEquals(emptyMap<String, String>(), TtsPrefs.of(backing).voices)
    }

    @Test
    fun decodeDropsEmptyValues() {
        assertEquals(
            mapOf("es" to "es-voice"),
            TtsPrefs.decodeVoiceMap("""{"es":"es-voice","fr":""}"""),
        )
    }
}
