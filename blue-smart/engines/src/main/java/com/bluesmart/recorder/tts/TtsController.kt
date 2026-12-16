package com.bluesmart.recorder.tts

import android.content.Context
import android.media.AudioAttributes
import android.os.Bundle
import android.os.SystemClock
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.speech.tts.Voice
import com.bluesmart.recorder.log.EventLog
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import java.text.BreakIterator
import java.util.Locale

enum class InitStatus { INITIALIZING, READY, FAILED }

data class EngineInfo(val packageName: String, val label: String)

data class VoiceInfo(
    val voice: Voice,
    val name: String = voice.name,
    val locale: Locale = voice.locale,
    val quality: Int = voice.quality,
    val latency: Int = voice.latency,
    val networkRequired: Boolean = voice.isNetworkConnectionRequired,
    val notInstalled: Boolean =
        voice.features?.contains(TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED) == true,
)

/** A voice reduced to what voice matching needs — the unit-test seam:
 * [Voice] can't be constructed off-device. */
data class VoicePick(val name: String, val lang: String, val networkRequired: Boolean)

/** Where TTS audio goes; routing to earbuds differs per usage (especially in call mode). */
enum class OutputUsage(val label: String, val usage: Int) {
    ASSISTANT("Assistant", AudioAttributes.USAGE_ASSISTANT),
    MEDIA("Media", AudioAttributes.USAGE_MEDIA),
    VOICE_COMMUNICATION("Voice call", AudioAttributes.USAGE_VOICE_COMMUNICATION);

    companion object {
        /**
         * The one output-channel decision for everything spoken to the
         * user: while the Bluetooth call link is up or coming up, only
         * call audio reaches the headset — every flow (agent replies,
         * status phrases, the music-mode interruption) collapses to
         * [VOICE_COMMUNICATION] whatever its configured channel, so
         * consecutive messages never split across routes. Otherwise the
         * configured channel applies.
         */
        fun resolve(configured: OutputUsage, callLinkActive: Boolean): OutputUsage =
            if (callLinkActive) VOICE_COMMUNICATION else configured
    }
}

data class TtsState(
    val initStatus: InitStatus = InitStatus.INITIALIZING,
    val engine: String? = null,
    val engines: List<EngineInfo> = emptyList(),
    val voices: List<VoiceInfo> = emptyList(),
    val speaking: Boolean = false,
    /** Voice of the current utterance, to show which ▶ is playing. */
    val speakingVoice: String? = null,
    /** Character range of the word being spoken (API 26+), in the full text. */
    val spokenRange: IntRange? = null,
    val lastError: String? = null,
    /** Time from the speak request to the first audio (onStart), in ms. */
    val lastLatencyMs: Long? = null,
)

/**
 * Wraps one [TextToSpeech] instance for the selected engine. Switching
 * engines shuts the old instance down and initializes a new one (async).
 */
class TtsController(context: Context, private val scope: CoroutineScope) {

    private val appContext = context.applicationContext
    private var tts: TextToSpeech? = null
    private val _state = MutableStateFlow(TtsState())
    val state: StateFlow<TtsState> = _state.asStateFlow()

    /** Bookkeeping for the current request (several utterances when split). */
    // Read from the TTS binder thread in the progress listener.
    @Volatile private var requestId = 0
    @Volatile private var requestedAt = 0L
    @Volatile private var chunkOffsets = emptyMap<String, Int>()
    @Volatile private var lastUtterance: String? = null

    /**
     * Language the engine speaks as far as we know — seeded at init from
     * the engine's current voice, refreshed by setVoice/setLanguage
     * results. Lets a reply's detected `lang` skip `setLanguage` calls
     * that would change nothing (engine churn).
     */
    private var appliedLang: String? = null

    /** Locale codes with no usable voice — logged once each, never spammed. */
    private val missingLangs = HashSet<String>()

    /** Initializes [enginePackage], or the system default engine when null. */
    fun init(enginePackage: String?) {
        tts?.shutdown()
        appliedLang = null
        missingLangs.clear()
        _state.update {
            it.copy(
                initStatus = InitStatus.INITIALIZING, engine = enginePackage,
                voices = emptyList(), speaking = false, speakingVoice = null, spokenRange = null,
            )
        }
        lateinit var created: TextToSpeech
        created = TextToSpeech(appContext, { status ->
            if (tts !== created) return@TextToSpeech // superseded by another engine switch
            onInit(created, status)
        }, enginePackage)
        created.setOnUtteranceProgressListener(progressListener)
        tts = created
    }

    private fun onInit(engine: TextToSpeech, status: Int) {
        if (status != TextToSpeech.SUCCESS) {
            EventLog.error("tts: init failed for ${_state.value.engine ?: "default engine"}")
            _state.update { it.copy(initStatus = InitStatus.FAILED, lastError = "init failed") }
            return
        }
        val engines = engine.engines.map { EngineInfo(it.name, it.label) }
        val current = _state.value.engine ?: engine.defaultEngine
        appliedLang = engine.voice?.locale?.language
        _state.update { it.copy(initStatus = InitStatus.READY, engine = current, engines = engines) }
        EventLog.add("tts: $current ready (${engines.size} engines installed)")
        queryVoices(engine)
        // Some engines only report voices a moment after init.
        if (_state.value.voices.isEmpty()) {
            scope.launch {
                delay(1_000)
                if (tts === engine) queryVoices(engine)
            }
        }
    }

    private fun queryVoices(engine: TextToSpeech) {
        val voices = try {
            engine.voices.orEmpty().map(::VoiceInfo).sortedBy { it.name }
        } catch (e: Exception) {
            EventLog.error("tts: could not list voices: ${e.message}")
            emptyList()
        }
        _state.update { it.copy(voices = voices) }
    }

    fun speak(text: String, voice: VoiceInfo?, rate: Float, pitch: Float, output: OutputUsage, lang: String? = null) {
        val engine = tts ?: return
        if (_state.value.initStatus != InitStatus.READY || text.isBlank()) return
        engine.setAudioAttributes(
            AudioAttributes.Builder()
                .setUsage(output.usage)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
        )
        if (voice != null) {
            // An explicit voice wins over the detected reply language —
            // same rule as the web client's picked voice vs Auto.
            if (engine.setVoice(voice.voice) != TextToSpeech.SUCCESS) {
                EventLog.error("tts: setVoice(${voice.name}) failed")
            } else {
                appliedLang = voice.locale.language
            }
        } else {
            applyLanguage(engine, lang)
        }
        engine.setSpeechRate(rate)
        engine.setPitch(pitch)

        val id = ++requestId
        val chunks = splitText(text, TextToSpeech.getMaxSpeechInputLength(), voice?.locale)
        val offsets = mutableMapOf<String, Int>()
        requestedAt = SystemClock.elapsedRealtime()
        _state.update {
            it.copy(speaking = true, speakingVoice = voice?.name, spokenRange = null, lastError = null)
        }
        chunks.forEachIndexed { index, (offset, chunk) ->
            val utteranceId = "r$id-$index"
            offsets[utteranceId] = offset
            val queueMode = if (index == 0) TextToSpeech.QUEUE_FLUSH else TextToSpeech.QUEUE_ADD
            if (engine.speak(chunk, queueMode, Bundle.EMPTY, utteranceId) != TextToSpeech.SUCCESS) {
                fail(utteranceId, "speak() rejected")
                return
            }
        }
        chunkOffsets = offsets
        lastUtterance = "r$id-${chunks.lastIndex}"
        EventLog.add(
            "tts: speak ${text.length} chars (${chunks.size} part(s)) voice=${voice?.name ?: "default"} " +
                "rate=%.2f pitch=%.2f output=${output.label}".format(rate, pitch)
        )
    }

    /**
     * The reply's server-detected language (`lang` on reply events)
     * switches the engine's language — only on a real change, so same-
     * language replies never pay a `setLanguage` round-trip. A locale
     * with no usable voice data keeps the current language and is
     * logged once per code.
     */
    private fun applyLanguage(engine: TextToSpeech, lang: String?) {
        val code = langCode(lang) ?: return
        if (code == appliedLang) return
        val result = engine.setLanguage(Locale(code))
        if (languageSet(result)) {
            appliedLang = code
            missingLangs.remove(code)
            EventLog.add("tts: reply language → $code")
        } else if (missingLangs.add(code)) {
            EventLog.error("tts: no voice data for $code — keeping ${appliedLang ?: "engine default"}")
        }
    }

    /** The voice a reply in [lang] speaks with: [mapped] when it names a
     * usable voice, else the first OFFLINE usable voice of that
     * language (see the companion [pickVoice]). */
    fun pickVoice(lang: String?, mapped: String?): VoiceInfo? {
        val usable = _state.value.voices.filter { !it.notInstalled }
        val name = pickVoice(usable.map { VoicePick(it.name, it.locale.language, it.networkRequired) }, lang, mapped)
        return usable.firstOrNull { it.name == name }
    }

    /** Char offset of the word being spoken in the full text, or 0 when the engine reports no ranges. */
    fun spokenOffset(): Int = _state.value.spokenRange?.first ?: 0

    fun stop() {
        tts?.stop()
        _state.update { it.copy(speaking = false, speakingVoice = null, spokenRange = null) }
    }

    fun shutdown() {
        tts?.shutdown()
        tts = null
    }

    private fun isCurrent(utteranceId: String?) =
        utteranceId != null && utteranceId.startsWith("r$requestId-")

    private fun fail(utteranceId: String?, error: String) {
        if (!isCurrent(utteranceId)) return
        EventLog.error("tts: error $error")
        _state.update {
            it.copy(speaking = false, speakingVoice = null, spokenRange = null, lastError = error)
        }
    }

    private val progressListener = object : UtteranceProgressListener() {
        override fun onStart(utteranceId: String?) {
            if (!isCurrent(utteranceId) || !utteranceId!!.endsWith("-0")) return
            val latency = SystemClock.elapsedRealtime() - requestedAt
            EventLog.debug("tts: first audio after $latency ms")
            _state.update { it.copy(lastLatencyMs = latency) }
        }

        override fun onDone(utteranceId: String?) {
            if (!isCurrent(utteranceId) || utteranceId != lastUtterance) return
            EventLog.add("tts: done")
            _state.update { it.copy(speaking = false, speakingVoice = null, spokenRange = null) }
        }

        override fun onStop(utteranceId: String?, interrupted: Boolean) {
            if (!isCurrent(utteranceId)) return
            _state.update { it.copy(speaking = false, speakingVoice = null, spokenRange = null) }
        }

        @Deprecated("Deprecated in Java")
        override fun onError(utteranceId: String?) = fail(utteranceId, "ERROR")

        override fun onError(utteranceId: String?, errorCode: Int) =
            fail(utteranceId, errorName(errorCode))

        override fun onRangeStart(utteranceId: String?, start: Int, end: Int, frame: Int) {
            if (!isCurrent(utteranceId)) return
            val offset = chunkOffsets[utteranceId] ?: return
            _state.update { it.copy(spokenRange = (offset + start) until (offset + end)) }
        }
    }

    companion object {
        /**
         * A reply event's `lang` normalized to an ISO 639-1 code — null
         * when absent, `und` (undetermined) or malformed: the engine
         * then keeps its current language.
         */
        fun langCode(lang: String?): String? {
            val code = lang?.trim()?.lowercase().orEmpty()
            return if (code.matches(Regex("[a-z]{2,3}")) && code != "und") code else null
        }

        /** True when a `setLanguage` result means the locale took effect. */
        fun languageSet(result: Int): Boolean =
            result != TextToSpeech.LANG_MISSING_DATA && result != TextToSpeech.LANG_NOT_SUPPORTED

        /**
         * The voice a reply in [lang] speaks with: [mapped] (its
         * per-language pick) when it names a usable voice, else
         * automatic — the first OFFLINE voice of that language, then
         * any matching voice, else null (the caller falls back to
         * `setLanguage`/the engine's current voice).
         */
        fun pickVoice(voices: List<VoicePick>, lang: String?, mapped: String?): String? {
            if (mapped != null && voices.any { it.name == mapped }) return mapped
            val code = langCode(lang) ?: return null
            val candidates = voices.filter { it.lang == code }
            return (candidates.firstOrNull { !it.networkRequired } ?: candidates.firstOrNull())?.name
        }

        fun errorName(code: Int): String = when (code) {
            TextToSpeech.ERROR_SYNTHESIS -> "ERROR_SYNTHESIS"
            TextToSpeech.ERROR_SERVICE -> "ERROR_SERVICE"
            TextToSpeech.ERROR_OUTPUT -> "ERROR_OUTPUT"
            TextToSpeech.ERROR_NETWORK -> "ERROR_NETWORK"
            TextToSpeech.ERROR_NETWORK_TIMEOUT -> "ERROR_NETWORK_TIMEOUT"
            TextToSpeech.ERROR_INVALID_REQUEST -> "ERROR_INVALID_REQUEST"
            TextToSpeech.ERROR_NOT_INSTALLED_YET -> "ERROR_NOT_INSTALLED_YET"
            else -> "ERROR ($code)"
        }

        /**
         * Splits [text] into (offset, chunk) pairs no longer than [max],
         * breaking at sentence boundaries when possible.
         */
        fun splitText(text: String, max: Int, locale: Locale?): List<Pair<Int, String>> {
            if (text.length <= max) return listOf(0 to text)
            val sentences = BreakIterator.getSentenceInstance(locale ?: Locale.getDefault())
            sentences.setText(text)
            val chunks = mutableListOf<Pair<Int, String>>()
            var chunkStart = 0
            var lastBoundary = 0
            var end = sentences.next()
            while (end != BreakIterator.DONE) {
                if (end - chunkStart > max) {
                    if (lastBoundary > chunkStart) {
                        chunks += chunkStart to text.substring(chunkStart, lastBoundary)
                        chunkStart = lastBoundary
                    }
                    // A single sentence longer than max: hard split.
                    while (end - chunkStart > max) {
                        chunks += chunkStart to text.substring(chunkStart, chunkStart + max)
                        chunkStart += max
                    }
                }
                lastBoundary = end
                end = sentences.next()
            }
            if (chunkStart < text.length) chunks += chunkStart to text.substring(chunkStart)
            return chunks
        }
    }
}
