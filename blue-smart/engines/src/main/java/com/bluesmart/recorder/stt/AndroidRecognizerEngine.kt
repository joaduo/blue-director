package com.bluesmart.recorder.stt

import android.app.Activity
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.media.AudioFormat
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.speech.ModelDownloadListener
import android.speech.RecognitionListener
import android.speech.RecognitionPart
import android.speech.RecognitionService
import android.speech.RecognitionSupport
import android.speech.RecognitionSupportCallback
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import androidx.annotation.RequiresApi
import androidx.core.content.ContextCompat
import androidx.core.os.BundleCompat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.callbackFlow
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.flow.flowOn
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import kotlin.coroutines.resume

/**
 * Platform [SpeechRecognizer]: the default recognition service
 * ([EngineKind.ANDROID_GOOGLE]) or the on-device one
 * ([EngineKind.ANDROID_ON_DEVICE], API 31+). All recognizer calls run on
 * the main thread, as the platform requires.
 */
class AndroidRecognizerEngine(context: Context, override val kind: EngineKind) : SttEngine {

    private val context = context.applicationContext
    private val onDevice = kind == EngineKind.ANDROID_ON_DEVICE

    override fun detail(options: SttOptions) = kind.id

    override val servicePackage: String?
        get() = if (onDevice) null else defaultServiceComponent()?.substringBefore('/')

    private fun defaultServiceComponent(): String? =
        runCatching { Settings.Secure.getString(context.contentResolver, "voice_recognition_service") }
            .getOrNull()?.takeIf { it.isNotBlank() }

    private fun available(): Boolean =
        if (onDevice) Build.VERSION.SDK_INT >= 31 && SpeechRecognizer.isOnDeviceRecognitionAvailable(context)
        else SpeechRecognizer.isRecognitionAvailable(context)

    private fun create(): SpeechRecognizer = when {
        !onDevice -> SpeechRecognizer.createSpeechRecognizer(context)
        Build.VERSION.SDK_INT >= 31 -> SpeechRecognizer.createOnDeviceSpeechRecognizer(context)
        else -> error("on-device recognition needs API 31")
    }

    override suspend fun diagnostics(): Map<String, Any?> = withContext(Dispatchers.Main) {
        val services = context.packageManager
            .queryIntentServices(Intent(RecognitionService.SERVICE_INTERFACE), 0)
            .map { "${it.serviceInfo.packageName}/${it.serviceInfo.name.substringAfterLast('.')}" }
        mapOf(
            "available" to available(),
            "sdk" to Build.VERSION.SDK_INT,
            "recognitionServices" to services,
            "defaultService" to defaultServiceComponent(),
            "onDeviceApi" to (Build.VERSION.SDK_INT >= 31),
            "audioSourceExtra" to if (Build.VERSION.SDK_INT >= 33) "API ok (service support confirmed per attempt)" else "needs API 33",
            "languageDetection" to if (Build.VERSION.SDK_INT >= 34) "API ok (service support confirmed per attempt)" else "needs API 34",
            "languageSupportQuery" to languageSupportSummary(),
        )
    }

    private suspend fun languageSupportSummary(): String =
        if (Build.VERSION.SDK_INT >= 33) {
            when (val r = checkSupport()) {
                is SupportResult.Ok -> "installed=${r.support.installedOnDeviceLanguages.size} " +
                    "pending=${r.support.pendingOnDeviceLanguages.size} " +
                    "onDevice=${r.support.supportedOnDeviceLanguages.size} " +
                    "online=${r.support.onlineLanguages.size}"
                is SupportResult.Failed -> "checkRecognitionSupport error ${errorName(r.code)}"
            }
        } else "needs API 33"

    override fun supportsLanguageDetection() = Build.VERSION.SDK_INT >= 34

    override suspend fun languages(options: SttOptions): List<LanguageInfo> {
        if (Build.VERSION.SDK_INT >= 33) {
            val r = checkSupport()
            if (r is SupportResult.Ok && r.isNotEmpty()) return r.toLanguages()
        }
        // Fallback: ask the voice search app for its language list, else offer
        // every language-region locale the system knows (support unknown).
        val tags = voiceDetailsLanguages().ifEmpty {
            java.util.Locale.getAvailableLocales()
                .filter { it.country.length == 2 && it.variant.isEmpty() && it.script.isEmpty() }
                .map { it.toLanguageTag() }
                .distinct()
        }
        return tags.map { LanguageInfo(it, LanguageStatus.UNKNOWN) }
    }

    private sealed interface SupportResult {
        @RequiresApi(33)
        data class Ok(val support: RecognitionSupport) : SupportResult {
            fun isNotEmpty() = support.installedOnDeviceLanguages.isNotEmpty() ||
                support.supportedOnDeviceLanguages.isNotEmpty() || support.onlineLanguages.isNotEmpty() ||
                support.pendingOnDeviceLanguages.isNotEmpty()

            fun toLanguages(): List<LanguageInfo> {
                val map = linkedMapOf<String, LanguageStatus>()
                support.onlineLanguages.forEach { map[it] = LanguageStatus.ONLINE }
                support.supportedOnDeviceLanguages.forEach { if (map[it] == null) map[it] = LanguageStatus.DOWNLOADABLE }
                support.pendingOnDeviceLanguages.forEach { map[it] = LanguageStatus.DOWNLOADING }
                support.installedOnDeviceLanguages.forEach { map[it] = LanguageStatus.INSTALLED }
                return map.map { (tag, status) -> LanguageInfo(tag, status) }
            }
        }
        data class Failed(val code: Int) : SupportResult
    }

    @RequiresApi(33)
    private suspend fun checkSupport(): SupportResult = withContext(Dispatchers.Main) {
        if (!available()) return@withContext SupportResult.Failed(SpeechRecognizer.ERROR_RECOGNIZER_BUSY)
        val recognizer = create()
        try {
            checkSupport(recognizer)
        } finally {
            recognizer.destroy()
        }
    }

    /** [checkSupport] on an already-created [recognizer] (a take's own instance). */
    @RequiresApi(33)
    private suspend fun checkSupport(recognizer: SpeechRecognizer): SupportResult =
        withTimeoutOrNull(5_000) {
            suspendCancellableCoroutine<SupportResult> { cont ->
                recognizer.checkRecognitionSupport(
                    Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH),
                    ContextCompat.getMainExecutor(context),
                    object : RecognitionSupportCallback {
                        override fun onSupportResult(support: RecognitionSupport) {
                            if (cont.isActive) cont.resume(SupportResult.Ok(support))
                        }

                        override fun onError(error: Int) {
                            if (cont.isActive) cont.resume(SupportResult.Failed(error))
                        }
                    }
                )
            }
        } ?: SupportResult.Failed(SpeechRecognizer.ERROR_SPEECH_TIMEOUT)

    private suspend fun voiceDetailsLanguages(): List<String> = withContext(Dispatchers.Main) {
        val intent = RecognizerIntent.getVoiceDetailsIntent(context) ?: return@withContext emptyList()
        withTimeoutOrNull(3_000) {
            suspendCancellableCoroutine { cont ->
                context.sendOrderedBroadcast(
                    intent, null,
                    object : BroadcastReceiver() {
                        override fun onReceive(c: Context, i: Intent) {
                            val extras = getResultExtras(true)
                            val langs = if (resultCode == Activity.RESULT_OK) {
                                extras.getStringArrayList(RecognizerIntent.EXTRA_SUPPORTED_LANGUAGES).orEmpty()
                            } else emptyList()
                            if (cont.isActive) cont.resume(langs)
                        }
                    },
                    null, Activity.RESULT_OK, null, null
                )
            }
        } ?: emptyList()
    }

    override fun download(languages: List<String>, options: SttOptions): Flow<String> = flow {
        if (!onDevice) {
            emit("downloads only apply to the on-device recognizer")
            return@flow
        }
        if (Build.VERSION.SDK_INT < 33) {
            emit("model download needs API 33")
            return@flow
        }
        for (tag in languages) {
            emit("$tag: requesting download…")
            emit("$tag: " + downloadOne(tag))
        }
    }.flowOn(Dispatchers.Main)

    @RequiresApi(33)
    private suspend fun downloadOne(tag: String): String {
        val recognizer = create()
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
            .putExtra(RecognizerIntent.EXTRA_LANGUAGE, tag)
        try {
            if (Build.VERSION.SDK_INT >= 34) return downloadWithProgress(recognizer, intent)
            recognizer.triggerModelDownload(intent)
            return "download triggered (no progress reports before API 34)"
        } finally {
            recognizer.destroy()
        }
    }

    @RequiresApi(34)
    private suspend fun downloadWithProgress(recognizer: SpeechRecognizer, intent: Intent): String =
        withTimeoutOrNull(10 * 60_000L) {
            suspendCancellableCoroutine<String> { cont ->
                recognizer.triggerModelDownload(
                    intent, ContextCompat.getMainExecutor(context),
                    object : ModelDownloadListener {
                        override fun onProgress(completedPercent: Int) = Unit
                        override fun onSuccess() { if (cont.isActive) cont.resume("downloaded") }
                        override fun onScheduled() { if (cont.isActive) cont.resume("scheduled (waits for Wi-Fi/charging)") }
                        override fun onError(error: Int) { if (cont.isActive) cont.resume("error ${errorName(error)}") }
                    }
                )
            }
        } ?: "timed out"

    override fun recognize(request: EngineRequest): Flow<SttEvent> = callbackFlow {
        if (!available()) {
            send(SttEvent.Error("UNAVAILABLE", "${kind.title} recognition is not available on this device"))
            close()
            awaitClose { }
            return@callbackFlow
        }
        val options = request.options
        val segmented = options.segmented && request.audio is EngineAudio.Pipe && Build.VERSION.SDK_INT >= 33
        var recognizer = create()
        val resolved = request.copy(languages = resolveLanguages(request.languages, options, recognizer))
        val intent = buildIntent(resolved, segmented)
        var retried = false
        lateinit var listener: RecognitionListener
        fun start() {
            recognizer.setRecognitionListener(listener)
            recognizer.startListening(intent)
        }
        fun restart() {
            recognizer.destroy()
            recognizer = create()
            start()
        }
        listener = object : RecognitionListener {
            override fun onReadyForSpeech(params: Bundle?) { trySend(SttEvent.Ready) }
            override fun onBeginningOfSpeech() { trySend(SttEvent.SpeechStart) }
            override fun onRmsChanged(rmsdB: Float) { trySend(SttEvent.Level(rmsdB)) }
            override fun onBufferReceived(buffer: ByteArray?) = Unit
            override fun onEndOfSpeech() { trySend(SttEvent.SpeechEnd) }

            override fun onError(error: Int) {
                // Some stacks drop the first service bind — retry once.
                if (!retried && error == SpeechRecognizer.ERROR_SERVER_DISCONNECTED) {
                    retried = true
                    restart()
                } else {
                    trySend(SttEvent.Error(errorName(error)))
                    close()
                }
            }

            override fun onPartialResults(partialResults: Bundle) {
                partialResults.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)
                    ?.firstOrNull()?.takeIf { it.isNotBlank() }
                    ?.let { trySend(SttEvent.Partial(it)) }
            }

            override fun onResults(results: Bundle) {
                trySend(segmentOf(results))
                if (!segmented) close()
            }

            override fun onSegmentResults(segmentResults: Bundle) {
                trySend(segmentOf(segmentResults))
            }

            override fun onEndOfSegmentedSession() {
                close()
            }

            override fun onLanguageDetection(results: Bundle) {
                val tag = results.getString(SpeechRecognizer.DETECTED_LANGUAGE) ?: return
                val level = results.getInt(SpeechRecognizer.LANGUAGE_DETECTION_CONFIDENCE_LEVEL, -1)
                trySend(SttEvent.LanguageDetected(tag, level.takeIf { it >= 0 }))
            }

            override fun onEvent(eventType: Int, params: Bundle?) = Unit
        }
        start()
        val stopJob = launch {
            request.stop.await()
            recognizer.stopListening()
        }
        awaitClose {
            stopJob.cancel()
            recognizer.cancel()
            recognizer.destroy()
        }
    }.flowOn(Dispatchers.Main)

    /**
     * Maps each requested tag onto a language the recognizer reports
     * supporting: a bare `es` or a region the on-device model lacks
     * (`es-419`) resolves to the nearest same-primary tag, preferring
     * installed over downloadable over online. Tags with no match pass
     * through unchanged so the engine's own error still surfaces.
     * [recognizer] is the take's own instance — the support probe must
     * not spin up a second one (bind churn disconnects some services).
     */
    private suspend fun resolveLanguages(
        tags: List<String>,
        options: SttOptions,
        recognizer: SpeechRecognizer,
    ): List<String> {
        if (tags.isEmpty()) return tags
        val supported = try {
            val found = if (Build.VERSION.SDK_INT >= 33) {
                when (val r = checkSupport(recognizer)) {
                    is SupportResult.Ok -> r.toLanguages()
                    is SupportResult.Failed -> emptyList()
                }
            } else {
                emptyList()
            }
            found.ifEmpty {
                voiceDetailsLanguages().map { LanguageInfo(it, LanguageStatus.UNKNOWN) }
            }
        } catch (_: Exception) {
            return tags
        }
        if (supported.isEmpty()) return tags
        fun rank(status: LanguageStatus) = when (status) {
            LanguageStatus.INSTALLED -> 0
            LanguageStatus.DOWNLOADING -> 1
            LanguageStatus.DOWNLOADABLE -> 2
            LanguageStatus.ONLINE -> 3
            else -> 4
        }
        return tags.map { tag ->
            if (supported.any { it.tag.equals(tag, ignoreCase = true) }) {
                tag
            } else {
                val primary = tag.substringBefore('-')
                supported
                    .filter { it.tag.substringBefore('-').equals(primary, ignoreCase = true) }
                    .minByOrNull { rank(it.status) }
                    ?.tag ?: tag
            }
        }
    }

    private fun buildIntent(request: EngineRequest, segmented: Boolean): Intent {
        val o = request.options
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
            .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            .putExtra(RecognizerIntent.EXTRA_CALLING_PACKAGE, context.packageName)
            .putExtra(RecognizerIntent.EXTRA_PARTIAL_RESULTS, o.partials)
            .putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, o.maxResults)
            .putExtra(RecognizerIntent.EXTRA_CONFIDENCE_SCORES, true)
        request.languages.firstOrNull()?.let { intent.putExtra(RecognizerIntent.EXTRA_LANGUAGE, it) }
        if (o.preferOffline) intent.putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true)
        o.silenceMs?.let {
            intent.putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_COMPLETE_SILENCE_LENGTH_MILLIS, it.toLong())
            intent.putExtra(RecognizerIntent.EXTRA_SPEECH_INPUT_POSSIBLY_COMPLETE_SILENCE_LENGTH_MILLIS, it.toLong())
        }
        val audio = request.audio
        if (audio is EngineAudio.Pipe && Build.VERSION.SDK_INT >= 33) {
            intent.putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE, audio.readEnd)
                .putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE_CHANNEL_COUNT, 1)
                .putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE_ENCODING, AudioFormat.ENCODING_PCM_16BIT)
                .putExtra(RecognizerIntent.EXTRA_AUDIO_SOURCE_SAMPLING_RATE, ENGINE_SAMPLE_RATE)
            if (segmented) {
                intent.putExtra(RecognizerIntent.EXTRA_SEGMENTED_SESSION, RecognizerIntent.EXTRA_AUDIO_SOURCE)
            }
        }
        if (Build.VERSION.SDK_INT >= 34) {
            if (o.wordTiming) {
                intent.putExtra(RecognizerIntent.EXTRA_REQUEST_WORD_TIMING, true)
                intent.putExtra(RecognizerIntent.EXTRA_REQUEST_WORD_CONFIDENCE, true)
            }
            if (request.languages.size > 1 && o.languageDetection) {
                val allowed = ArrayList(request.languages)
                intent.putExtra(RecognizerIntent.EXTRA_ENABLE_LANGUAGE_DETECTION, true)
                    .putStringArrayListExtra(RecognizerIntent.EXTRA_LANGUAGE_DETECTION_ALLOWED_LANGUAGES, allowed)
                if (o.languageSwitch) {
                    intent.putExtra(RecognizerIntent.EXTRA_ENABLE_LANGUAGE_SWITCH, RecognizerIntent.LANGUAGE_SWITCH_BALANCED)
                        .putStringArrayListExtra(RecognizerIntent.EXTRA_LANGUAGE_SWITCH_ALLOWED_LANGUAGES, allowed)
                }
            }
        }
        return intent
    }

    private fun segmentOf(results: Bundle): SttEvent.Segment {
        val texts = results.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION).orEmpty()
        // Services that don't score fill the array with 0 (or -1): treat that as "no score".
        val scores = results.getFloatArray(SpeechRecognizer.CONFIDENCE_SCORES)?.takeIf { a -> a.any { it > 0f } }
        val alternatives = texts.mapIndexed { i, text ->
            Alternative(text, scores?.getOrNull(i)?.takeIf { it >= 0f })
        }
        val words = if (Build.VERSION.SDK_INT >= 34) {
            BundleCompat.getParcelableArrayList(results, SpeechRecognizer.RECOGNITION_PARTS, RecognitionPart::class.java)
                .orEmpty()
                .map { WordTiming(it.formattedText ?: it.rawText, it.timestampMillis, it.confidenceLevel) }
        } else emptyList()
        return SttEvent.Segment(alternatives, words)
    }

    companion object {
        fun errorName(code: Int): String = when (code) {
            SpeechRecognizer.ERROR_NETWORK_TIMEOUT -> "ERROR_NETWORK_TIMEOUT"
            SpeechRecognizer.ERROR_NETWORK -> "ERROR_NETWORK"
            SpeechRecognizer.ERROR_AUDIO -> "ERROR_AUDIO"
            SpeechRecognizer.ERROR_SERVER -> "ERROR_SERVER"
            SpeechRecognizer.ERROR_CLIENT -> "ERROR_CLIENT"
            SpeechRecognizer.ERROR_SPEECH_TIMEOUT -> "ERROR_SPEECH_TIMEOUT"
            SpeechRecognizer.ERROR_NO_MATCH -> "ERROR_NO_MATCH"
            SpeechRecognizer.ERROR_RECOGNIZER_BUSY -> "ERROR_RECOGNIZER_BUSY"
            SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> "ERROR_INSUFFICIENT_PERMISSIONS"
            SpeechRecognizer.ERROR_TOO_MANY_REQUESTS -> "ERROR_TOO_MANY_REQUESTS"
            SpeechRecognizer.ERROR_SERVER_DISCONNECTED -> "ERROR_SERVER_DISCONNECTED"
            SpeechRecognizer.ERROR_LANGUAGE_NOT_SUPPORTED -> "ERROR_LANGUAGE_NOT_SUPPORTED"
            SpeechRecognizer.ERROR_LANGUAGE_UNAVAILABLE -> "ERROR_LANGUAGE_UNAVAILABLE"
            SpeechRecognizer.ERROR_CANNOT_CHECK_SUPPORT -> "ERROR_CANNOT_CHECK_SUPPORT"
            SpeechRecognizer.ERROR_CANNOT_LISTEN_TO_DOWNLOAD_EVENTS -> "ERROR_CANNOT_LISTEN_TO_DOWNLOAD_EVENTS"
            else -> "ERROR ($code)"
        }
    }
}
