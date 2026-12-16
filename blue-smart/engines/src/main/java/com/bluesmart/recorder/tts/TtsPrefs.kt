package com.bluesmart.recorder.tts

import android.content.Context
import android.content.SharedPreferences
import org.json.JSONObject

/** Persisted TTS choices, meant to be reused by Phase 2's reply playback. */
class TtsPrefs private constructor(private val prefs: SharedPreferences) {

    constructor(context: Context) : this(
        context.applicationContext
            .getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)
    )

    var engine: String?
        get() = prefs.getString(KEY_ENGINE, null)
        set(value) = prefs.edit().putString(KEY_ENGINE, value).apply()

    /** Legacy single-voice pick — superseded by [voices]; kept only as a
     * global fallback until it migrates under its language. */
    var voice: String?
        get() = prefs.getString(KEY_VOICE, null)
        set(value) = prefs.edit().putString(KEY_VOICE, value).apply()

    /** Per-language voice picks (ISO 639-1 → voice name): a reply's
     * detected language selects its mapped voice; unmapped languages
     * auto-match (offline voices preferred). */
    var voices: Map<String, String>
        get() = decodeVoiceMap(prefs.getString(KEY_VOICES, null))
        set(value) = prefs.edit()
            .putString(KEY_VOICES, if (value.isEmpty()) null else encodeVoiceMap(value))
            .apply()

    /** Pick the voice for a reply language — null resets it to automatic. */
    fun setVoiceFor(lang: String, voiceName: String?) {
        voices = if (voiceName == null) voices - lang else voices + (lang to voiceName)
        // The map is authoritative once touched — a legacy pick that
        // never migrated must not shadow the other languages.
        voice = null
    }

    var rate: Float
        get() = prefs.getFloat(KEY_RATE, 1f)
        set(value) = prefs.edit().putFloat(KEY_RATE, value).apply()

    var pitch: Float
        get() = prefs.getFloat(KEY_PITCH, 1f)
        set(value) = prefs.edit().putFloat(KEY_PITCH, value).apply()

    var output: OutputUsage
        get() = prefs.getString(KEY_OUTPUT, null)
            ?.let { name -> OutputUsage.entries.firstOrNull { it.name == name } }
            ?: OutputUsage.ASSISTANT
        set(value) = prefs.edit().putString(KEY_OUTPUT, value.name).apply()

    companion object {
        /** A prefs view over an arbitrary [SharedPreferences] — the unit tests' seam. */
        fun of(prefs: SharedPreferences) = TtsPrefs(prefs)

        fun encodeVoiceMap(map: Map<String, String>): String =
            JSONObject(map).toString()

        /** A stored map json — corrupt/absent data is an empty map, never a crash. */
        fun decodeVoiceMap(json: String?): Map<String, String> {
            if (json.isNullOrEmpty()) return emptyMap()
            val obj = runCatching { JSONObject(json) }.getOrNull() ?: return emptyMap()
            return obj.keys().asSequence().mapNotNull { key ->
                obj.optString(key).takeIf { it.isNotEmpty() }?.let { key to it }
            }.toMap()
        }

        private const val KEY_ENGINE = "tts_engine"
        private const val KEY_VOICE = "tts_voice"
        private const val KEY_VOICES = "tts_voices"
        private const val KEY_RATE = "tts_rate"
        private const val KEY_PITCH = "tts_pitch"
        private const val KEY_OUTPUT = "tts_output"
    }
}
