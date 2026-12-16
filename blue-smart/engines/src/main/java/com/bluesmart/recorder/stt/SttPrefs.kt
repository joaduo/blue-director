package com.bluesmart.recorder.stt

import android.content.Context
import android.content.SharedPreferences
import org.json.JSONArray
import org.json.JSONObject

/** Per-engine STT choices (language subset, options, source). */
class SttPrefs private constructor(private val prefs: SharedPreferences) {

    constructor(context: Context) : this(
        context.applicationContext
            .getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)
    )

    fun languages(kind: EngineKind): List<String> =
        prefs.getString("stt_${kind.id}_languages", null)
            ?.let { s -> JSONArray(s).let { a -> (0 until a.length()).map { a.getString(it) } } }
            ?: emptyList()

    fun setLanguages(kind: EngineKind, tags: List<String>) =
        prefs.edit().putString("stt_${kind.id}_languages", JSONArray(tags).toString()).apply()

    fun options(kind: EngineKind): SttOptions =
        prefs.getString("stt_${kind.id}_options", null)
            ?.let { runCatching { SttOptions.fromJson(JSONObject(it)) }.getOrNull() }
            ?: SttOptions()

    fun setOptions(kind: EngineKind, options: SttOptions) =
        prefs.edit().putString("stt_${kind.id}_options", options.toJson().toString()).apply()

    fun source(kind: EngineKind): SourceKind =
        SourceKind.fromId(prefs.getString("stt_${kind.id}_source", "") ?: "") ?: SourceKind.PHONE_MIC

    fun setSource(kind: EngineKind, source: SourceKind) =
        prefs.edit().putString("stt_${kind.id}_source", source.id).apply()

    companion object {
        /** A prefs view over an arbitrary [SharedPreferences] — the unit tests' seam. */
        fun of(prefs: SharedPreferences) = SttPrefs(prefs)
    }
}
