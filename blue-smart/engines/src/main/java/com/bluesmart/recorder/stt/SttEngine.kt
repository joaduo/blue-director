package com.bluesmart.recorder.stt

import android.os.ParcelFileDescriptor
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.flow.Flow
import java.io.File

/** Audio handed to an engine for one recognition. */
sealed interface EngineAudio {
    /** 16 kHz mono PCM; EOF ends the audio. */
    data class Pipe(val readEnd: ParcelFileDescriptor, val fromFile: Boolean) : EngineAudio
    /** The engine opens the microphone itself (no WAV is saved). */
    data object Mic : EngineAudio
    /** ML Kit one-shot: the engine decodes the file. */
    data class OneShotFile(val file: File) : EngineAudio
}

data class EngineRequest(
    val languages: List<String>,
    val audio: EngineAudio,
    val options: SttOptions,
    /** Completed when the user stops a live session (the pipe also hits EOF). */
    val stop: CompletableDeferred<Unit> = CompletableDeferred(),
)

interface SttEngine {
    val kind: EngineKind

    /** Engine label for JSON, e.g. "android-ondevice" or "mlkit-basic". */
    fun detail(options: SttOptions): String

    /** Package of the recognition service, if known. */
    val servicePackage: String?

    /** Key/value facts for the diagnostics card and `STT_DIAGNOSTICS`. */
    suspend fun diagnostics(): Map<String, Any?>

    suspend fun languages(options: SttOptions): List<LanguageInfo>

    /** Whether one request can detect among several languages. */
    fun supportsLanguageDetection(): Boolean

    /** Downloads models for [languages]; emits progress messages. */
    fun download(languages: List<String>, options: SttOptions): Flow<String>

    /**
     * Runs one recognition. The flow completes when the engine has
     * delivered its final result (or failed); cancelling it aborts.
     */
    fun recognize(request: EngineRequest): Flow<SttEvent>
}

/** Raw-text label for a missing piece of information. */
fun Throwable.describe() = "${javaClass.simpleName}: ${message ?: ""}".trim()

fun File.isWav() = extension.equals("wav", ignoreCase = true)
