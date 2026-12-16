package com.bluesmart.recorder.stt

import android.media.AudioFormat
import android.os.Build
import com.google.mlkit.genai.common.DownloadStatus
import com.google.mlkit.genai.common.FeatureStatus
import com.google.mlkit.genai.common.GenAiException
import com.google.mlkit.genai.common.audio.AudioSource
import com.google.mlkit.genai.speechrecognition.SpeechRecognition
import com.google.mlkit.genai.speechrecognition.SpeechRecognizer
import com.google.mlkit.genai.speechrecognition.SpeechRecognizerOptions
import com.google.mlkit.genai.speechrecognition.SpeechRecognizerResponse
import com.google.mlkit.genai.speechrecognition.speechRecognizerOptions
import com.google.mlkit.genai.speechrecognition.speechRecognizerRequest
import kotlinx.coroutines.channels.awaitClose
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.callbackFlow
import kotlinx.coroutines.flow.flow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import java.util.Locale

/**
 * ML Kit GenAI speech recognition (alpha). One locale per request; the mode
 * (basic / advanced) is an option. Advanced needs AICore + Gemini Nano.
 */
class MlKitEngine : SttEngine {

    override val kind = EngineKind.MLKIT

    override fun detail(options: SttOptions) = "mlkit-${options.mlKitMode.id}"

    override val servicePackage: String? = null

    private fun client(tag: String, mode: MlKitMode): SpeechRecognizer =
        SpeechRecognition.getClient(speechRecognizerOptions {
            locale = Locale.forLanguageTag(tag)
            preferredMode = when (mode) {
                MlKitMode.BASIC -> SpeechRecognizerOptions.Mode.MODE_BASIC
                MlKitMode.ADVANCED -> SpeechRecognizerOptions.Mode.MODE_ADVANCED
            }
        })

    private suspend fun status(tag: String, mode: MlKitMode): Int? =
        withTimeoutOrNull(STATUS_TIMEOUT_MS) {
            runCatching { client(tag, mode).use { it.checkStatus() } }.getOrNull()
        }

    override suspend fun diagnostics(): Map<String, Any?> {
        val probe = "en-US"
        return mapOf(
            "sdk" to Build.VERSION.SDK_INT,
            "basicApi" to (Build.VERSION.SDK_INT >= 31),
            "basic($probe)" to statusName(status(probe, MlKitMode.BASIC)),
            "advanced($probe)" to statusName(status(probe, MlKitMode.ADVANCED)),
        )
    }

    override fun supportsLanguageDetection() = false

    override suspend fun languages(options: SttOptions): List<LanguageInfo> {
        val table = if (options.mlKitMode == MlKitMode.ADVANCED) ADVANCED_LOCALES else BASIC_LOCALES
        return table.map { tag ->
            val status = when (status(tag, options.mlKitMode)) {
                FeatureStatus.AVAILABLE -> LanguageStatus.INSTALLED
                FeatureStatus.DOWNLOADABLE -> LanguageStatus.DOWNLOADABLE
                FeatureStatus.DOWNLOADING -> LanguageStatus.DOWNLOADING
                FeatureStatus.UNAVAILABLE -> LanguageStatus.UNAVAILABLE
                else -> LanguageStatus.UNKNOWN
            }
            LanguageInfo(tag, status)
        }
    }

    override fun download(languages: List<String>, options: SttOptions): Flow<String> = flow {
        for (tag in languages) {
            val recognizer = client(tag, options.mlKitMode)
            try {
                val status = recognizer.checkStatus()
                if (status != FeatureStatus.DOWNLOADABLE) {
                    emit("$tag: ${statusName(status)}, nothing to download")
                    continue
                }
                var total = 0L
                recognizer.download().collect { s ->
                    when (s) {
                        is DownloadStatus.DownloadStarted -> {
                            total = s.bytesToDownload
                            emit("$tag: downloading ${total / 1024} KB…")
                        }
                        is DownloadStatus.DownloadProgress ->
                            if (total > 0) emit("$tag: ${s.totalBytesDownloaded * 100 / total}%")
                        is DownloadStatus.DownloadCompleted -> emit("$tag: downloaded")
                        is DownloadStatus.DownloadFailed -> emit("$tag: download failed: ${errorName(s.e)}")
                    }
                }
            } catch (e: Exception) {
                emit("$tag: ${e.describe()}")
            } finally {
                recognizer.close()
            }
        }
    }

    override fun recognize(request: EngineRequest): Flow<SttEvent> = callbackFlow {
        val tag = request.languages.firstOrNull() ?: "en-US"
        val recognizer = client(tag, request.options.mlKitMode)
        val source: AudioSource = when (val audio = request.audio) {
            is EngineAudio.Pipe -> AudioSource.fromPfd(
                audio.readEnd, AudioSource.Mode.STREAMING,
                AudioFormat.Builder()
                    .setSampleRate(ENGINE_SAMPLE_RATE)
                    .setChannelMask(AudioFormat.CHANNEL_IN_MONO)
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .build()
            )
            is EngineAudio.OneShotFile -> AudioSource.fromFile(audio.file)
            EngineAudio.Mic -> if (Build.VERSION.SDK_INT >= 31) AudioSource.fromMic() else error("ML Kit mic input needs API 31")
        }
        val streaming = request.audio !is EngineAudio.OneShotFile
        val job = launch {
            try {
                val status = withTimeoutOrNull(STATUS_TIMEOUT_MS * 2) { recognizer.checkStatus() }
                if (status != FeatureStatus.AVAILABLE) {
                    send(SttEvent.Error("MODEL_${statusName(status)}", "$tag ${request.options.mlKitMode.id} model is ${statusName(status)}"))
                    return@launch
                }
                send(SttEvent.Ready)
                val req = speechRecognizerRequest {
                    audioSource = source
                    if (streaming && request.options.wordTiming) recognitionOptions { enableWordTiming = true }
                }
                recognizer.startRecognition(req).collect { r ->
                    when (r) {
                        is SpeechRecognizerResponse.PartialTextResponse ->
                            if (r.text.isNotBlank()) send(SttEvent.Partial(r.text))
                        is SpeechRecognizerResponse.FinalTextResponse -> send(
                            SttEvent.Segment(
                                listOf(Alternative(r.text, null)),
                                r.wordTimings.map { WordTiming(it.text, it.timestampMs) },
                            )
                        )
                        is SpeechRecognizerResponse.AudioLevelResponse -> send(SttEvent.Level(r.audioLevel.toFloat()))
                        is SpeechRecognizerResponse.ErrorResponse -> send(SttEvent.Error(errorName(r.e), r.e.message))
                        is SpeechRecognizerResponse.CompletedResponse -> Unit
                    }
                }
            } catch (e: GenAiException) {
                send(SttEvent.Error(errorName(e), e.message))
            } catch (e: kotlinx.coroutines.CancellationException) {
                throw e
            } catch (e: Exception) {
                send(SttEvent.Error("EXCEPTION", e.describe()))
            }
            close()
        }
        val stopJob = launch {
            request.stop.await()
            if (request.audio is EngineAudio.Mic) runCatching { recognizer.stopRecognition() }
        }
        awaitClose {
            stopJob.cancel()
            job.cancel()
            runCatching { source.close() }
            recognizer.close()
        }
    }

    companion object {
        private const val STATUS_TIMEOUT_MS = 5_000L

        fun statusName(status: Int?): String = when (status) {
            FeatureStatus.AVAILABLE -> "AVAILABLE"
            FeatureStatus.DOWNLOADABLE -> "DOWNLOADABLE"
            FeatureStatus.DOWNLOADING -> "DOWNLOADING"
            FeatureStatus.UNAVAILABLE -> "UNAVAILABLE"
            null -> "ERROR"
            else -> "STATUS_$status"
        }

        fun errorName(e: GenAiException): String = "GENAI_${e.errorCode}" +
            if (e.aiCoreErrorCode != 0) "/AICORE_${e.aiCoreErrorCode}" else ""

        /**
         * Documented locales (1.0.0-alpha2 docs). Many are marked beta there
         * (higher word error rate); check the docs, beta flags aren't tracked here.
         */
        val BASIC_LOCALES = listOf(
            "cmn-Hans-CN", "cmn-Hant-TW", "de-DE", "en-US", "es-ES", "fr-FR", "hi-IN", "it-IT",
            "ja-JP", "ko-KR", "pl-PL", "pt-BR", "ru-RU", "tr-TR", "vi-VN",
        )
        val ADVANCED_LOCALES = listOf(
            "ar-SA", "cmn-Hans-CN", "cmn-Hant-TW", "da-DK", "de-DE", "en-US", "es-ES", "fr-FR",
            "hi-IN", "id-ID", "it-IT", "ja-JP", "ko-KR", "nl-NL", "pl-PL", "pt-PT", "ru-RU",
            "sv-SE", "th-TH", "tr-TR", "vi-VN",
        )
    }
}
