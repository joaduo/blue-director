package com.bluesmart.recorder.stt

import org.json.JSONArray
import org.json.JSONObject

/** STT engines under test. [id] is what JSON and adb automation use. */
enum class EngineKind(val id: String, val title: String) {
    ANDROID_GOOGLE("android-google", "Android · Google"),
    ANDROID_ON_DEVICE("android-ondevice", "Android · On-device"),
    MLKIT("mlkit", "ML Kit GenAI");

    companion object {
        fun fromId(id: String): EngineKind? = entries.firstOrNull { it.id == id }
    }
}

/** Where a session's audio comes from. */
enum class SourceKind(val id: String, val label: String) {
    PHONE_MIC("phone-mic", "Phone mic"),
    HEADSET_MIC("headset-mic", "Headset mic"),
    RECORDING("recording", "Recording");

    companion object {
        fun fromId(id: String): SourceKind? = entries.firstOrNull { it.id == id }
    }
}

/** How the engine receives audio. */
enum class AudioPath(val id: String) {
    /** Our capture/feeder writes 16 kHz mono PCM into a pipe (WAV always saved). */
    APP_PIPE("app-pipe"),
    /** The engine opens the mic itself (fallback; no WAV). Live only. */
    ENGINE_MIC("engine-mic"),
    /** ML Kit one-shot file input (`AudioSource.fromFile`). Recording only. */
    FILE_ONE_SHOT("file-oneshot"),
}

enum class MlKitMode(val id: String) { BASIC("basic"), ADVANCED("advanced") }

enum class Pace(val id: String) { REALTIME("realtime"), FAST("fast") }

data class SttOptions(
    val partials: Boolean = true,
    val maxResults: Int = 3,
    val preferOffline: Boolean = false,
    val wordTiming: Boolean = false,
    /** Android: keep the session open until the audio ends (`EXTRA_SEGMENTED_SESSION`). */
    val segmented: Boolean = true,
    /** Android 14+: with several languages, detect among them. Otherwise run once per language. */
    val languageDetection: Boolean = true,
    val languageSwitch: Boolean = false,
    val mlKitMode: MlKitMode = MlKitMode.BASIC,
    /** ML Kit with a recording: stream it through the pipe (word timing works) or one-shot. */
    val mlKitOneShot: Boolean = false,
    val pace: Pace = Pace.REALTIME,
    val engineMic: Boolean = false,
    /** Android `EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS`, null = engine default. */
    val silenceMs: Int? = null,
) {
    fun toJson(): JSONObject = JSONObject()
        .put("partials", partials)
        .put("maxResults", maxResults)
        .put("preferOffline", preferOffline)
        .put("wordTiming", wordTiming)
        .put("segmented", segmented)
        .put("languageDetection", languageDetection)
        .put("languageSwitch", languageSwitch)
        .put("mlKitMode", mlKitMode.id)
        .put("mlKitOneShot", mlKitOneShot)
        .put("pace", pace.id)
        .put("engineMic", engineMic)
        .put("silenceMs", silenceMs ?: JSONObject.NULL)

    companion object {
        /** Reads the fields present in [json] over [base]; unknown keys are ignored. */
        fun fromJson(json: JSONObject, base: SttOptions = SttOptions()) = SttOptions(
            partials = json.optBoolean("partials", base.partials),
            maxResults = json.optInt("maxResults", base.maxResults).coerceIn(1, 10),
            preferOffline = json.optBoolean("preferOffline", base.preferOffline),
            wordTiming = json.optBoolean("wordTiming", base.wordTiming),
            segmented = json.optBoolean("segmented", base.segmented),
            languageDetection = json.optBoolean("languageDetection", base.languageDetection),
            languageSwitch = json.optBoolean("languageSwitch", base.languageSwitch),
            mlKitMode = MlKitMode.entries.firstOrNull { it.id == json.optString("mlKitMode") } ?: base.mlKitMode,
            mlKitOneShot = json.optBoolean("mlKitOneShot", base.mlKitOneShot),
            pace = Pace.entries.firstOrNull { it.id == json.optString("pace") } ?: base.pace,
            engineMic = json.optBoolean("engineMic", base.engineMic),
            silenceMs = if (json.has("silenceMs") && !json.isNull("silenceMs")) json.getInt("silenceMs") else base.silenceMs,
        )
    }
}

enum class LanguageStatus(val label: String) {
    INSTALLED("installed"),
    DOWNLOADING("downloading"),
    DOWNLOADABLE("downloadable"),
    ONLINE("online"),
    UNAVAILABLE("unavailable"),
    UNKNOWN("?"),
}

/** One language an engine offers. [tag] is BCP-47 (e.g. "es-AR"). */
data class LanguageInfo(val tag: String, val status: LanguageStatus)

data class Alternative(val text: String, val confidence: Float?)

data class WordTiming(val text: String, val startMs: Long, val confidence: Int? = null)

/** Events from an engine during one recognition. */
sealed interface SttEvent {
    data object Ready : SttEvent
    data object SpeechStart : SttEvent
    data object SpeechEnd : SttEvent
    data class Level(val db: Float) : SttEvent
    data class Partial(val text: String) : SttEvent
    /** A finished segment (or the whole result for non-segmented sessions). */
    data class Segment(val alternatives: List<Alternative>, val words: List<WordTiming> = emptyList()) : SttEvent
    data class LanguageDetected(val tag: String, val confidence: Int?) : SttEvent
    data class Error(val code: String, val message: String? = null) : SttEvent
    /** Download progress etc., logged only. */
    data class Info(val message: String) : SttEvent
}

/** Times in ms since the attempt started (t0). */
data class Metrics(
    val readyMs: Long? = null,
    val firstPartialMs: Long? = null,
    val speechEndMs: Long? = null,
    val finalMs: Long? = null,
    val audioMs: Long? = null,
) {
    val finalAfterEndMs: Long? get() = if (finalMs != null && speechEndMs != null) finalMs - speechEndMs else null

    /** Real-time factor for recordings: processing time / audio duration. */
    fun rtf(fromFile: Boolean): Double? =
        if (fromFile && finalMs != null && audioMs != null && audioMs > 0) finalMs.toDouble() / audioMs else null
}

/** One finished recognition run, as stored in the JSON sidecar. */
data class Attempt(
    val id: String,
    val runId: String?,
    val at: String,
    val engine: EngineKind,
    val engineDetail: String,
    val service: String?,
    val mode: String,                   // "live" | "file"
    val audioPath: AudioPath,
    val languages: List<String>,
    val detectedLanguage: String?,
    val options: SttOptions,
    val segments: List<SttEvent.Segment>,
    val metrics: Metrics,
    val error: SttEvent.Error?,
) {
    val text: String
        get() = segments.mapNotNull { it.alternatives.firstOrNull()?.text?.trim()?.takeIf(String::isNotEmpty) }
            .joinToString(" ")

    /** Alternatives only make sense as a whole for single-segment results. */
    val alternatives: List<Alternative>
        get() = segments.singleOrNull()?.alternatives ?: listOf(Alternative(text, null))

    val topConfidence: Float? get() = segments.singleOrNull()?.alternatives?.firstOrNull()?.confidence

    fun toJson(): JSONObject = JSONObject()
        .put("id", id)
        .put("runId", runId ?: JSONObject.NULL)
        .put("at", at)
        .put("engine", engineDetail)
        .put("service", service ?: JSONObject.NULL)
        .put("mode", mode)
        .put("audio", audioPath.id)
        .put("languages", JSONArray(languages))
        .put("detectedLanguage", detectedLanguage ?: JSONObject.NULL)
        .put("options", options.toJson())
        .put(
            "result", JSONObject()
                .put("text", text)
                .put("alternatives", JSONArray(alternatives.map { it.toJson() }))
                .put("segments", JSONArray(segments.map { seg ->
                    JSONObject()
                        .put("alternatives", JSONArray(seg.alternatives.map { it.toJson() }))
                        .put("words", JSONArray(seg.words.map { w ->
                            JSONObject().put("text", w.text).put("startMs", w.startMs)
                                .put("confidence", w.confidence ?: JSONObject.NULL)
                        }))
                }))
        )
        .put(
            "metrics", JSONObject()
                .put("readyMs", metrics.readyMs ?: JSONObject.NULL)
                .put("firstPartialMs", metrics.firstPartialMs ?: JSONObject.NULL)
                .put("speechEndMs", metrics.speechEndMs ?: JSONObject.NULL)
                .put("finalMs", metrics.finalMs ?: JSONObject.NULL)
                .put("finalAfterEndMs", metrics.finalAfterEndMs ?: JSONObject.NULL)
                .put("audioMs", metrics.audioMs ?: JSONObject.NULL)
                .put("rtf", metrics.rtf(mode == "file") ?: JSONObject.NULL)
        )
        .put(
            "error",
            error?.let { JSONObject().put("code", it.code).put("message", it.message ?: JSONObject.NULL) }
                ?: JSONObject.NULL
        )

    private fun Alternative.toJson() =
        JSONObject().put("text", text).put("confidence", confidence?.toDouble() ?: JSONObject.NULL)
}
