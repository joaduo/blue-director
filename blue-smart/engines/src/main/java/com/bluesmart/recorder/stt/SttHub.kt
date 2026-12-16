package com.bluesmart.recorder.stt

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.os.SystemClock
import android.util.Log
import androidx.core.content.ContextCompat
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.recordings.Recordings
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelChildren
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.selects.onTimeout
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import kotlin.coroutines.resume

/** What to run. [file] is required for [SourceKind.RECORDING]. */
data class RunSpec(
    val engine: EngineKind,
    val source: SourceKind,
    val languages: List<String>,
    val options: SttOptions,
    val file: File? = null,
    val runId: String? = null,
    /** Live sessions stop by themselves after this many seconds (automation). */
    val maxSeconds: Int? = null,
)

enum class RunPhase { IDLE, PREPARING, LISTENING, FINISHING }

/** Live view of the current (or last) attempt, shared by all STT screens. */
data class SttLiveState(
    val phase: RunPhase = RunPhase.IDLE,
    val spec: RunSpec? = null,
    val partial: String = "",
    val segments: List<SttEvent.Segment> = emptyList(),
    val detectedLanguage: String? = null,
    val levelDb: Float = -90f,
    val metrics: Metrics = Metrics(),
    val error: SttEvent.Error? = null,
    val lastAttempt: Attempt? = null,
    /** Audio of the last attempt (null for engine-mic sessions). */
    val lastWav: File? = null,
    val lastSidecar: File? = null,
    /** Runs waiting for the current one to finish. */
    val queued: Int = 0,
    /** Short progress messages (downloads, batch runs). */
    val messages: List<String> = emptyList(),
) {
    val busy: Boolean get() = phase != RunPhase.IDLE
}

/**
 * Process-wide STT orchestrator: owns the engines, runs one attempt at a
 * time (mic + recognizer are exclusive), records live audio to WAV, feeds
 * engines through a pipe, measures latencies and appends every attempt to
 * the recording's JSON sidecar. Runs survive screen navigation.
 */
class SttHub private constructor(context: Context) {

    private val appContext = context.applicationContext
    val store = TranscriptStore(appContext)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val mutex = Mutex()
    private val engines = mapOf(
        EngineKind.ANDROID_GOOGLE to AndroidRecognizerEngine(appContext, EngineKind.ANDROID_GOOGLE),
        EngineKind.ANDROID_ON_DEVICE to AndroidRecognizerEngine(appContext, EngineKind.ANDROID_ON_DEVICE),
        EngineKind.MLKIT to MlKitEngine(),
    )

    private val _state = MutableStateFlow(SttLiveState())
    val state: StateFlow<SttLiveState> = _state.asStateFlow()

    @Volatile private var userStop: CompletableDeferred<Unit>? = null

    fun engine(kind: EngineKind): SttEngine = engines.getValue(kind)

    /** Queues [spec] (plus batch runs for extra languages). */
    fun launch(spec: RunSpec, onDone: (List<Attempt>) -> Unit = {}): Job = scope.launch {
        onDone(run(spec))
    }

    /** Runs [spec] and returns its attempts (several when a language subset is batched). */
    suspend fun run(spec: RunSpec): List<Attempt> {
        _state.update { it.copy(queued = it.queued + 1) }
        return mutex.withLock {
            _state.update { it.copy(queued = it.queued - 1) }
            runBatch(spec)
        }
    }

    /** Runs every other engine on [file] with the same languages/options. */
    fun launchOthers(file: File, except: EngineKind?, languages: List<String>, options: SttOptions, runId: String? = null) =
        scope.launch {
            for (kind in EngineKind.entries) {
                if (kind == except) continue
                run(RunSpec(kind, SourceKind.RECORDING, languages, options, file, runId))
            }
        }

    /** Stops the live session (or cuts a file feed short); the engine then finalizes. */
    fun stop() {
        userStop?.complete(Unit)
    }

    fun download(kind: EngineKind, languages: List<String>, options: SttOptions) = scope.launch {
        engine(kind).download(languages, options).collect { msg ->
            EventLog.debug("stt download (${kind.id}): $msg")
            message(msg)
        }
    }

    private fun message(msg: String) = _state.update { it.copy(messages = (it.messages + msg).takeLast(20)) }

    private suspend fun runBatch(spec: RunSpec): List<Attempt> {
        val engine = engine(spec.engine)
        val oneRequest = spec.languages.size <= 1 ||
            (spec.options.languageDetection && engine.supportsLanguageDetection())
        if (oneRequest) return listOf(runOne(spec, spec.languages))

        // Batch: first language as asked (live or file), the rest on the saved audio.
        val first = runOne(spec, spec.languages.take(1))
        val wav = _state.value.lastWav ?: spec.file
        if (wav == null) {
            message("no audio saved (engine mic): other languages skipped")
            return listOf(first)
        }
        val rest = spec.languages.drop(1).map { tag ->
            message("batch: ${spec.engine.id} $tag on ${wav.name}")
            runOne(spec.copy(source = SourceKind.RECORDING, file = wav), listOf(tag))
        }
        return listOf(first) + rest
    }

    @OptIn(ExperimentalCoroutinesApi::class) // select onTimeout
    private suspend fun runOne(spec: RunSpec, languages: List<String>): Attempt {
        val engine = engine(spec.engine)
        val live = spec.source != SourceKind.RECORDING
        val t0 = SystemClock.elapsedRealtime()
        fun now() = SystemClock.elapsedRealtime() - t0
        _state.update {
            SttLiveState(
                phase = RunPhase.PREPARING, spec = spec.copy(languages = languages),
                queued = it.queued, messages = it.messages,
                lastAttempt = it.lastAttempt, lastWav = it.lastWav, lastSidecar = it.lastSidecar,
            )
        }

        var metrics = Metrics()
        val segments = mutableListOf<SttEvent.Segment>()
        var detected: String? = null
        var error: SttEvent.Error? = null
        var wav: File? = null
        var audioPath = AudioPath.APP_PIPE
        var capture: PcmCapture? = null
        var feeder: WavFeeder? = null
        var pipe: PcmPipe? = null
        var holdsCallLink = false
        var deviceName: String? = null
        var audioEndMs: Long? = null
        var lastSpeechEndMs: Long? = null
        var engineDoneBeforeAudioEnd = false
        val stopSignal = CompletableDeferred<Unit>().also { userStop = it }

        try {
            // ---- audio setup ----
            val audio: EngineAudio = when {
                live && blockedMic() != null -> throw RunError("MIC_BUSY", blockedMic())
                live && spec.options.engineMic -> {
                    audioPath = AudioPath.ENGINE_MIC
                    EngineAudio.Mic
                }
                live -> {
                    val bluetooth = spec.source == SourceKind.HEADSET_MIC
                    val device = if (bluetooth) bluetoothInput() ?: throw RunError("NO_HEADSET", "no Bluetooth mic connected") else null
                    if (bluetooth) {
                        holdsCallLink = true
                        if (!acquireCallLink(device!!)) throw RunError("CALL_LINK", "Bluetooth call link did not open")
                        deviceName = device.productName?.toString()
                    }
                    wav = File(Recordings.dir(appContext), "stt_" + stamp() + ".wav")
                    pipe = PcmPipe()
                    capture = PcmCapture(wav, pipe) { db -> _state.update { it.copy(levelDb = db) } }
                        .also { it.start(device, bluetooth) }
                    EngineAudio.Pipe(pipe.readEnd, fromFile = false)
                }
                else -> {
                    val file = spec.file ?: throw RunError("NO_FILE", "no recording selected")
                    if (!file.exists()) throw RunError("NO_FILE", "${file.name} not found")
                    wav = file
                    if (spec.engine == EngineKind.MLKIT && spec.options.mlKitOneShot) {
                        audioPath = AudioPath.FILE_ONE_SHOT
                        metrics = metrics.copy(audioMs = runCatching { com.bluesmart.recorder.audio.WavFile.readInfo(file).durationMs }.getOrNull())
                        EngineAudio.OneShotFile(file)
                    } else {
                        pipe = PcmPipe()
                        // ML Kit streaming needs real-time pace (its buffer overflows otherwise).
                        val realtime = spec.options.pace == Pace.REALTIME || spec.engine == EngineKind.MLKIT
                        feeder = WavFeeder(file, pipe, realtime)
                        metrics = metrics.copy(audioMs = feeder.durationMs)
                        EngineAudio.Pipe(pipe.readEnd, fromFile = true)
                    }
                }
            }

            val request = EngineRequest(languages, audio, spec.options)
            _state.update { it.copy(phase = RunPhase.LISTENING) }
            EventLog.add("stt: ${engine.detail(spec.options)} ${spec.source.id} ${languages.joinToString(",")}" +
                (wav?.let { " (${it.name})" } ?: ""))

            coroutineScope {
                val audioEnded = CompletableDeferred<Unit>()
                fun startFeeder() {
                    val f = feeder ?: return
                    feeder = null
                    f.start { audioEnded.complete(Unit) }
                    launch { stopSignal.await(); f.cancel() }
                }

                val events = launch {
                    engine.recognize(request).collect { e ->
                        when (e) {
                            SttEvent.Ready -> {
                                if (metrics.readyMs == null) metrics = metrics.copy(readyMs = now())
                                startFeeder()
                            }
                            SttEvent.SpeechStart -> Unit
                            SttEvent.SpeechEnd -> lastSpeechEndMs = now()
                            is SttEvent.Level -> if (capture == null) _state.update { it.copy(levelDb = e.db) }
                            is SttEvent.Partial -> {
                                if (metrics.firstPartialMs == null) metrics = metrics.copy(firstPartialMs = now())
                                _state.update { it.copy(partial = e.text, metrics = metrics) }
                            }
                            is SttEvent.Segment -> {
                                segments += e
                                metrics = metrics.copy(finalMs = now())
                                _state.update { it.copy(segments = segments.toList(), partial = "", metrics = metrics) }
                            }
                            is SttEvent.LanguageDetected -> {
                                detected = e.tag
                                _state.update { it.copy(detectedLanguage = e.tag) }
                            }
                            is SttEvent.Error -> {
                                error = e
                                _state.update { it.copy(error = e) }
                            }
                            is SttEvent.Info -> message(e.message)
                        }
                        _state.update { it.copy(metrics = metrics) }
                    }
                }
                // Recognizers that never report "ready" still get the file after a grace period.
                launch { delay(2_000); startFeeder() }

                // ---- wait for the end of the audio ----
                val maxMs = spec.maxSeconds?.let { it * 1000L }
                select<Unit> {
                    events.onJoin { }
                    stopSignal.onAwait { }
                    audioEnded.onAwait { }
                    if (maxMs != null) onTimeout(maxMs) { }
                }
                if (live) {
                    // User stop, time limit, or the engine finished on its own (end of speech).
                    capture?.let { c -> metrics = metrics.copy(audioMs = withContext(Dispatchers.IO) { c.stop() }) }
                    capture = null
                    audioEndMs = now()
                    request.stop.complete(Unit)
                } else if (!audioEnded.isCompleted && events.isActive) {
                    // File: wait for the feed to finish (or a user stop) before the finish timeout.
                    select<Unit> {
                        events.onJoin { }
                        audioEnded.onAwait { }
                        stopSignal.onAwait { }
                    }
                }
                // One-shot files are complete from the start; otherwise the audio ended now.
                if (audioEndMs == null) audioEndMs = if (audioPath == AudioPath.FILE_ONE_SHOT) 0L else now()
                engineDoneBeforeAudioEnd = !events.isActive
                request.stop.complete(Unit)

                // ---- wait for the final result ----
                _state.update { it.copy(phase = RunPhase.FINISHING) }
                if (withTimeoutOrNull(FINISH_TIMEOUT_MS) { events.join() } == null) {
                    events.cancel()
                    if (error == null && segments.isEmpty()) error = SttEvent.Error("TIMEOUT", "no final result ${FINISH_TIMEOUT_MS / 1000}s after the audio ended")
                }
                // Helpers waiting for a user stop / the start grace period must not keep the scope alive.
                coroutineContext.cancelChildren()
            }
        } catch (e: RunError) {
            error = SttEvent.Error(e.code, e.message)
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            error = SttEvent.Error("EXCEPTION", e.describe())
        } finally {
            withContext(NonCancellable) {
                capture?.let { c -> metrics = metrics.copy(audioMs = withContext(Dispatchers.IO) { c.stop() }) }
                feeder?.cancel()
                runCatching { pipe?.readEnd?.close() }
                if (holdsCallLink) withContext(Dispatchers.Main) { CallLink.release(CALL_LINK_HOLDER) }
            }
            userStop = null
        }

        // "Speech end" for the key latency: when the audio ended (user stop, end of
        // file), unless the engine finished by itself before that (end-of-speech
        // detection in a non-segmented live session): then its last speech end.
        metrics = metrics.copy(
            speechEndMs = if (engineDoneBeforeAudioEnd) lastSpeechEndMs ?: audioEndMs else audioEndMs ?: lastSpeechEndMs
        )
        if (segments.isNotEmpty() && metrics.finalMs == null) metrics = metrics.copy(finalMs = now())

        val attempt = Attempt(
            id = "",
            runId = spec.runId,
            at = TranscriptStore.isoTime(),
            engine = spec.engine,
            engineDetail = engine.detail(spec.options),
            service = engine.servicePackage,
            mode = if (live) "live" else "file",
            audioPath = audioPath,
            languages = languages,
            detectedLanguage = detected,
            options = spec.options,
            segments = segments.toList(),
            metrics = metrics,
            error = error,
        )
        val sidecar = withContext(Dispatchers.IO) {
            val savedWav = wav
            if (savedWav != null && savedWav.exists()) {
                val source = if (live) spec.source.id else "file"
                store.append(savedWav, source, deviceName, attempt)
            } else {
                store.appendWithoutAudio("stt_" + stamp(), attempt)
            }
        }
        report(attempt, wav, sidecar)
        _state.update {
            it.copy(
                phase = RunPhase.IDLE, lastAttempt = attempt, lastWav = wav?.takeIf { f -> f.exists() },
                lastSidecar = sidecar, metrics = metrics, error = error, levelDb = -90f,
            )
        }
        return attempt
    }

    private fun report(attempt: Attempt, wav: File?, sidecar: File) {
        val m = attempt.metrics
        val logLine = "stt: ${attempt.engineDetail} ${attempt.languages.joinToString(",")} → " +
            (attempt.error?.let { "${it.code} " } ?: "") +
            "\"${attempt.text.take(60)}\" final+${m.finalAfterEndMs ?: "?"}ms"
        if (attempt.error == null) EventLog.add(logLine) else EventLog.error(logLine)
        val line = JSONObject()
            .put("runId", attempt.runId ?: JSONObject.NULL)
            .put("file", wav?.name ?: JSONObject.NULL)
            .put("sidecar", sidecar.name)
            .put("engine", attempt.engineDetail)
            .put("languages", org.json.JSONArray(attempt.languages))
            .put("status", if (attempt.error == null) "ok" else "error")
            .put("error", attempt.error?.code ?: JSONObject.NULL)
            .put("text", attempt.text)
            .put("finalAfterEndMs", m.finalAfterEndMs ?: JSONObject.NULL)
        Log.i(LOG_TAG, "STT_RESULT $line")
    }

    /** Why live STT can't use the mic right now, or null. */
    private fun blockedMic(): String? = when {
        ContextCompat.checkSelfPermission(appContext, Manifest.permission.RECORD_AUDIO) !=
            PackageManager.PERMISSION_GRANTED -> "RECORD_AUDIO not granted"
        MicBusy.busy.value -> "the recorder is using the mic"
        else -> null
    }

    private fun bluetoothInput(): AudioDeviceInfo? {
        val saved = MicPicker.resolveDevice(appContext)
        if (MicPicker.isBluetoothMic(saved)) return saved
        return appContext.getSystemService(AudioManager::class.java)
            .getDevices(AudioManager.GET_DEVICES_INPUTS)
            .firstOrNull { MicPicker.isBluetoothMic(it) }
    }

    private suspend fun acquireCallLink(device: AudioDeviceInfo): Boolean = withContext(Dispatchers.Main) {
        suspendCancellableCoroutine { cont ->
            CallLink.acquire(appContext, CALL_LINK_HOLDER, device) { ok -> if (cont.isActive) cont.resume(ok) }
        }
    }

    private class RunError(val code: String, message: String?) : Exception(message)

    companion object {
        const val LOG_TAG = "BlueSmartStt"
        private const val CALL_LINK_HOLDER = "stt"
        private const val FINISH_TIMEOUT_MS = 20_000L

        @Volatile private var instance: SttHub? = null

        fun get(context: Context): SttHub =
            instance ?: synchronized(this) { instance ?: SttHub(context).also { instance = it } }

        private fun stamp(): String = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
    }
}
