package com.bluesmart.recorder.service

import android.annotation.SuppressLint
import android.app.Service
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.media.MediaRecorder
import android.os.Build
import android.os.Handler
import android.os.SystemClock
import com.bluesmart.recorder.audio.BluetoothMicRoute
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.blue.Earcons
import com.bluesmart.recorder.blue.HandsFree
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.audio.MusicAttenuator
import com.bluesmart.recorder.audio.OpusOggSink
import com.bluesmart.recorder.audio.SpeechGate
import com.bluesmart.recorder.audio.Take
import com.bluesmart.recorder.audio.TakeSink
import com.bluesmart.recorder.audio.VoiceRecorder
import com.bluesmart.recorder.audio.WavFileSink
import com.bluesmart.recorder.audio.WavMemorySink
import com.bluesmart.recorder.blue.BlueCodec
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BlueReplies
import com.bluesmart.recorder.blue.BlueUploader
import com.bluesmart.recorder.blue.DetectionLog
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.blue.UploadOutcome
import com.bluesmart.recorder.blue.bitrate
import com.bluesmart.recorder.blue.codec
import com.bluesmart.recorder.blue.handsFree
import com.bluesmart.recorder.blue.maxTakeSeconds
import com.bluesmart.recorder.blue.recordDuck
import com.bluesmart.recorder.blue.silenceThreshold
import com.bluesmart.recorder.blue.startOrigins
import com.bluesmart.recorder.blue.thresholdEnabled
import com.bluesmart.recorder.blue.trimPauseMs
import com.bluesmart.recorder.blue.trimSilences
import com.bluesmart.recorder.blue.vadSilenceMs
import com.bluesmart.recorder.log.CommandLog
import com.bluesmart.recorder.log.EventLog

/**
 * The take state machine — IDLE → [CONNECTING (Bluetooth mic, call link not
 * open yet)] → RECORDING → IDLE. [RecorderState.recording] is true for
 * CONNECTING and RECORDING, so the session reports "playing" and the next
 * toggle (a pause) means stop / cancel.
 * Also owns origin tracking ([pendingOrigin]): the controller command a
 * start/stop is attributed to, peeked and consumed by the take and the
 * media-key dispatch.
 * [Host] is the service back-channel for replies, prefs, collaborators and
 * permissions.
 */
internal class TakeCapture(
    private val service: Service,
    private val host: Host,
) {
    interface Host {
        fun replies(): BlueReplies?
        fun bluePrefs(): BluePrefs
        fun earcons(): Earcons
        fun musicAttenuator(): MusicAttenuator
        fun silentSession(): SilentMediaSession
        fun calibration(): CalibrationCapture
        fun takePipeline(): BlueTakePipeline
        fun handsFreeLoop(): HandsFreeLoop
        fun audioManager(): AudioManager
        fun mainHandler(): Handler
        fun hasMicPermission(): Boolean
        fun hasBluetoothConnectPermission(): Boolean
    }

    private val replies: BlueReplies? get() = host.replies()
    private val bluePrefs: BluePrefs get() = host.bluePrefs()
    private val earcons: Earcons get() = host.earcons()
    private val musicAttenuator: MusicAttenuator get() = host.musicAttenuator()
    private val silentSession: SilentMediaSession get() = host.silentSession()
    private val calibration: CalibrationCapture get() = host.calibration()
    private val takePipeline: BlueTakePipeline get() = host.takePipeline()
    private val handsFreeLoop: HandsFreeLoop get() = host.handsFreeLoop()
    private val audioManager: AudioManager get() = host.audioManager()
    private val mainHandler: Handler get() = host.mainHandler()

    /** Last command a controller sent, until a start/stop consumes it. */
    private var pendingOrigin: TakeOrigin? = null
    /** Who started the current take. */
    private var takeOrigin: TakeOrigin? = null
    /** Conversation followed when the current take started — its prompt is pinned to it. */
    private var takeConversation: String? = null
    /** The current take is being stopped by the length limit. */
    private var stoppingAtLimit = false
    /** Pending capture start behind the take-start beep; a stop cancels it. */
    private var captureLead: Runnable? = null
    /** Pending start beep behind a just-opened call link's settle wait; a stop cancels it. */
    private var linkSettle: Runnable? = null

    /** Gate on the take in flight (blue mode): VAD hooks and the voiced verdict live in it. */
    private var currentGate: SpeechGate? = null

    private var recorder: VoiceRecorder? = null

    private val limitWarning = Runnable { replies?.limitWarning() }
    private val limitStop = Runnable {
        stoppingAtLimit = true
        pendingOrigin = TakeOrigin(TakeOrigin.LIMIT, "${bluePrefs.maxTakeSeconds} s", SystemClock.elapsedRealtime())
        stop()
    }

    /** Refreshes the "● 42" title once per second while recording. */
    private val timerTick = object : Runnable {
        override fun run() {
            if (!ServiceStatus.current.recording) return
            val left = secondsLeft()
            ServiceStatus.update { it.copy(secondsLeft = left?.takeIf { s -> s <= LIMIT_WARNING_SECONDS }) }
            silentSession.refreshMediaState()
            mainHandler.postDelayed(this, TIMER_TICK_MS)
        }
    }

    /** The slider retunes the gate of a take in flight — see the prefs listener. */
    fun retune(rms: Float) {
        currentGate?.activity?.minRms = rms
    }

    /** Service teardown: every take-timer callback off the main handler. */
    fun cancelTimers() {
        mainHandler.removeCallbacks(timerTick)
        mainHandler.removeCallbacks(limitWarning)
        mainHandler.removeCallbacks(limitStop)
        captureLead?.let { mainHandler.removeCallbacks(it) }
        linkSettle?.let { mainHandler.removeCallbacks(it) }
    }

    // ---- Who sent the command ----

    fun noteOrigin(packageName: String, command: String) {
        pendingOrigin = TakeOrigin(packageName, command, SystemClock.elapsedRealtime())
    }

    /** The command behind the current start/stop if it arrived just before — left in place. */
    fun peekOrigin(): TakeOrigin? =
        pendingOrigin?.takeIf { SystemClock.elapsedRealtime() - it.atElapsed <= ORIGIN_MAX_AGE_MS }

    /** The command behind the current start/stop, if it arrived just before. */
    fun consumeOrigin(): TakeOrigin {
        val origin = peekOrigin()
        pendingOrigin = null
        return origin ?: TakeOrigin(TakeOrigin.UNKNOWN, "?", SystemClock.elapsedRealtime())
    }

    /** The loop's own take — a user-less take tagged as hands-free. */
    fun startLoopTake() {
        pendingOrigin = TakeOrigin(TakeOrigin.APP, HANDS_FREE_COMMAND, SystemClock.elapsedRealtime())
        start()
    }

    /** A take in flight ends the usual way: sent, saved or discarded as if the user had stopped it. */
    fun stopOpenTake(originCommand: String) {
        if (ServiceStatus.current.recording) {
            pendingOrigin = TakeOrigin(TakeOrigin.APP, originCommand, SystemClock.elapsedRealtime())
            stop()
        }
    }

    /** Names the Bluetooth devices connected right now, to tell a car from a headset in the log. */
    @SuppressLint("MissingPermission")
    private fun bluetoothDevices(): String {
        if (!host.hasBluetoothConnectPermission()) return ""
        return try {
            val names = audioManager.getDevices(AudioManager.GET_DEVICES_OUTPUTS)
                .filter {
                    it.type == AudioDeviceInfo.TYPE_BLUETOOTH_A2DP || it.type == AudioDeviceInfo.TYPE_BLUETOOTH_SCO
                }
                .map { it.productName.toString() }
                .distinct()
            if (names.isEmpty()) "" else " [bt: ${names.joinToString()}]"
        } catch (e: Exception) {
            ""
        }
    }

    /** Seconds left before the blue-mode take limit; null without a limit or a take. */
    private fun secondsLeft(): Int? {
        val state = ServiceStatus.current
        val limit = bluePrefs.maxTakeSeconds
        if (state.mode != ServiceMode.BLUE || limit <= 0 || state.startedAtElapsed == 0L) return null
        val elapsed = (SystemClock.elapsedRealtime() - state.startedAtElapsed) / 1000
        return (limit - elapsed).toInt().coerceAtLeast(0)
    }

    fun toggle() {
        if (ServiceStatus.current.recording) stop() else start()
    }

    fun start() {
        if (ServiceStatus.current.recording) return
        // One capture at a time: a take supersedes a measurement in flight.
        calibration.stop()
        val origin = consumeOrigin()
        val loopTake = origin.command == HANDS_FREE_COMMAND
        if (!host.hasMicPermission()) {
            EventLog.error(tag = EventLog.AUDIO, message = "RECORD_AUDIO not granted — open the app and grant it")
            // A loop take that can never start would retry on every state
            // change — park the loop where the user can see it.
            if (loopTake) handsFreeLoop.pause("mic permission missing")
            return
        }
        val blue = ServiceStatus.current.mode == ServiceMode.BLUE
        // "Start a take from" gates external senders; a loop reopen is the
        // app itself — hands-free already means "open the mic by itself".
        if (blue && !loopTake && origin.originClass !in bluePrefs.startOrigins) {
            CommandLog.add(service, "start ignored: $origin is not allowed to start a take${bluetoothDevices()}")
            return
        }
        CommandLog.add(service, "recording started by $origin${bluetoothDevices()}")
        // A take the user (or a device) started wakes a paused hands-free loop.
        if (!loopTake) handsFreeLoop.resume()
        // A take — the loop's or the user's — pays the reopen debt.
        handsFreeLoop.clearReopenOwed()
        takeOrigin = origin
        // The prompt is pinned to the conversation followed NOW — a switch
        // during the take must not reroute it to wherever the user lands.
        takeConversation = if (blue) replies?.conversationRef else null
        stoppingAtLimit = false
        val device = MicPicker.resolveDevice(service)
        ServiceStatus.update { it.copy(phase = Phase.RECORDING, startedBy = origin.packageName) }
        replies?.onTakeStarted() // a spoken report or reply must not end up in the take
        if (blue) {
            // Music playing would end up in the take: duck or pause it. With
            // no focus held, another player's music can really be sounding
            // alongside our silent loop — the attenuator only counts theirs.
            val duck = bluePrefs.recordDuck
            musicAttenuator.begin(
                MusicAttenuator.Reason.TAKE,
                duck.mode,
                duck.strength,
            )
        }
        // Pause the real player (not the wrapper, to avoid looping back here).
        silentSession.pauseLoop()

        when {
            !MicPicker.isBluetoothMic(device) -> beginCapture(device, bluetooth = false)
            !host.hasBluetoothConnectPermission() -> {
                EventLog.error(tag = EventLog.AUDIO, message = "BLUETOOTH_CONNECT not granted — recording from the phone mic")
                beginCapture(null, bluetooth = false)
            }
            CallLink.state == BluetoothMicRoute.State.OPEN -> {
                // Already open (keep call mode, or held by an STT session): hold it too.
                CallLink.acquire(service, RecordingMediaService.CALL_LINK_HOLDER, device!!) {}
                beginCapture(device, bluetooth = true)
            }
            else -> {
                ServiceStatus.update { it.copy(phase = Phase.CONNECTING) }
                silentSession.refreshMediaState()
                CallLink.acquire(service, RecordingMediaService.CALL_LINK_HOLDER, device!!) { ok ->
                    if (!ServiceStatus.current.connecting) return@acquire // cancelled meanwhile
                    if (ok) {
                        // The link just reported open — audio written this
                        // early can still be dropped while the route settles,
                        // so the start beep waits it out. Still CONNECTING:
                        // a cancel aborts the settle like one during the open.
                        val settle = Runnable {
                            linkSettle = null
                            if (!ServiceStatus.current.connecting) return@Runnable
                            ServiceStatus.update { it.copy(phase = Phase.RECORDING) }
                            beginCapture(device, bluetooth = true)
                        }
                        linkSettle = settle
                        mainHandler.postDelayed(settle, CALL_LINK_SETTLE_MS)
                    } else {
                        ServiceStatus.update { it.copy(phase = Phase.RECORDING) }
                        EventLog.error(tag = EventLog.AUDIO, message = "bluetooth mic unavailable — recording from the phone mic")
                        beginCapture(null, bluetooth = false)
                    }
                }
            }
        }
    }

    /**
     * Plays the take-start beep, then starts AudioRecord once it finished:
     * the beep is still sounding when the mic goes live, so opening the
     * capture first would put it inside the take — the gate
     * counts it as voice and a quiet take sends itself instead of being
     * discarded. For Bluetooth the call link must already be open.
     */
    private fun beginCapture(device: AudioDeviceInfo?, bluetooth: Boolean) {
        val blue = ServiceStatus.current.mode == ServiceMode.BLUE
        earcons.takeStarted()
        captureLead?.let { mainHandler.removeCallbacks(it) }
        val lead = Runnable {
            captureLead = null
            // Stopped (or superseded) while the beep played — capture never opens.
            if (!ServiceStatus.current.recording || recorder != null) return@Runnable
            val rec = VoiceRecorder(service)
            fun start(sink: TakeSink): String = if (bluetooth) {
                // VOICE_COMMUNICATION is the source the platform routes to the call link.
                rec.start(device, MediaRecorder.AudioSource.VOICE_COMMUNICATION, VoiceRecorder.BLUETOOTH_RATES, sink)
            } else {
                val rates = if (blue) VoiceRecorder.SPEECH_RATES else VoiceRecorder.DEFAULT_RATES
                rec.start(device, MediaRecorder.AudioSource.MIC, rates, sink)
            }
            try {
                val label = if (!blue) {
                    start(WavFileSink(service))
                } else if (bluePrefs.codec == BlueCodec.OPUS && Build.VERSION.SDK_INT >= 29) {
                    try {
                        start(blueTakeSink(OpusOggSink(bluePrefs.bitrate)))
                    } catch (e: Exception) {
                        EventLog.error(tag = EventLog.AUDIO, message = "opus encoder unavailable (${e.message}) — sending WAV")
                        start(blueTakeSink(WavMemorySink()))
                    }
                } else {
                    start(blueTakeSink(WavMemorySink()))
                }
                recorder = rec
                ServiceStatus.update {
                    it.copy(
                        phase = Phase.RECORDING,
                        currentFile = label,
                        startedAtElapsed = SystemClock.elapsedRealtime(),
                    )
                }
                // Capture is really open — CONNECTING and the beep lead may have delayed this point.
                silentSession.refreshMediaState()
                mainHandler.postDelayed(timerTick, TIMER_TICK_MS)
                val limit = bluePrefs.maxTakeSeconds
                if (blue && limit > 0) {
                    if (limit > LIMIT_WARNING_SECONDS) {
                        mainHandler.postDelayed(limitWarning, (limit - LIMIT_WARNING_SECONDS) * 1000L)
                    }
                    mainHandler.postDelayed(limitStop, limit * 1000L)
                }
                EventLog.add(tag = EventLog.AUDIO, message =
                    "recording started -> $label (input: ${device?.productName ?: "default"}" +
                        if (bluetooth) ", call link)" else ")"
                )
            } catch (e: Exception) {
                EventLog.error(tag = EventLog.AUDIO, message = "failed to start recording: ${e.message}")
                // A loop take that can never open would retry on every settle.
                if (takeOrigin?.command == HANDS_FREE_COMMAND) handsFreeLoop.pause("capture failed")
                resetToIdle()
            }
        }
        captureLead = lead
        mainHandler.postDelayed(lead, TAKE_BEEP_LEAD_MS)
    }

    /**
     * Wraps a blue-mode take's sink in the speech gate: per-frame RMS feeds the
     * take's VAD (implicit in hands-free), the voiced verdict filters pure-silence
     * takes and long pauses collapse when "trim silences" is on.
     */
    private fun blueTakeSink(inner: TakeSink): TakeSink {
        val vad = if (bluePrefs.handsFree) {
            HandsFree.Vad(bluePrefs.vadSilenceMs.toLong(), SystemClock.elapsedRealtime())
        } else {
            null
        }
        val gate = SpeechGate(
            inner,
            // Threshold off: minRms 0 voices every frame — the local filter
            // decides nothing and the server's VAD is the authority.
            voiceRms = if (bluePrefs.thresholdEnabled) bluePrefs.silenceThreshold / 1000f else 0f,
            maxPauseMs = if (bluePrefs.trimSilences) bluePrefs.trimPauseMs else null,
        )
        gate.onFrame = { rms, voice -> onGateFrame(gate, vad, rms, voice) }
        currentGate = gate
        return gate
    }

    /**
     * One gated frame, on the capture thread: feeds the level meter and the
     * take's VAD, whose decision is applied on the main thread.
     */
    private fun onGateFrame(gate: SpeechGate, vad: HandsFree.Vad?, rms: Float, voice: Boolean) {
        if (vad != null && !vad.fired) {
            val at = SystemClock.elapsedRealtime()
            when (vad.onFrame(voice, at)) {
                HandsFree.Event.END_OF_SPEECH -> mainHandler.post {
                    if (gate === currentGate) {
                        pendingOrigin = TakeOrigin(TakeOrigin.VAD, "silence", at)
                        stop()
                    }
                }
                HandsFree.Event.NO_SPEECH -> mainHandler.post {
                    if (gate === currentGate) {
                        pendingOrigin = TakeOrigin(TakeOrigin.VAD, "no speech", at)
                        stop(StopReason.DISCARD_SILENT)
                    }
                }
                null -> Unit
            }
        }
        ServiceStatus.setMicLevel(
            MicLevel(
                rms,
                gate.activity.enterRms,
                voice,
                vad?.quietMs ?: 0L,
                vad?.quietLimitMs ?: 0L,
                vad?.voiced ?: false,
                gate.activity.floor,
            )
        )
    }

    fun stop(reason: StopReason = StopReason.SEND) {
        if (!ServiceStatus.current.recording) return
        val stopOrigin = consumeOrigin()
        val startOrigin = takeOrigin
        val conversation = takeConversation
        val atLimit = stoppingAtLimit
        takeOrigin = null
        takeConversation = null
        stoppingAtLimit = false
        if (ServiceStatus.current.connecting) {
            CommandLog.add(service, "recording cancelled while connecting the headset mic, by $stopOrigin")
            // Capture is not open yet, so every stop here is a user cancel —
            // including the watch's "play to cancel" that arrives as SEND.
            handsFreeLoop.pause("canceled by $stopOrigin")
            resetToIdle()
            return
        }
        if (captureLead != null) {
            // Still in the beep lead — the capture never opened.
            CommandLog.add(service, "recording cancelled during the start beep, by $stopOrigin")
            handsFreeLoop.pause("canceled by $stopOrigin")
            resetToIdle()
            return
        }
        CommandLog.add(
            service,
            if (atLimit) "recording stopped at the ${bluePrefs.maxTakeSeconds} s limit"
            else "recording stopped by $stopOrigin"
        )
        mainHandler.removeCallbacks(timerTick)
        val result = try {
            recorder?.stop()
        } catch (e: Exception) {
            EventLog.error(tag = EventLog.AUDIO, message = "error stopping recorder: ${e.message}")
            null
        }
        recorder = null
        // Music back before the stop beep, so the beep plays at full volume.
        musicAttenuator.end(MusicAttenuator.Reason.TAKE)
        // Capture really closed; confirm it before the take is saved or sent.
        // The call link stays up until the beep drained — dropping the route
        // while it still sounds would clip its tail on the headset.
        val beepMs = if (result != null) earcons.takeStopped() else 0L
        resetToIdle(callLinkReleaseDelayMs = if (beepMs > 0) beepMs + CALL_LINK_DRAIN_MS else 0L)
        val take = result?.take
        val summary = result?.let {
            "%.1fs, %d Hz, peak %d%s".format(
                it.seconds, it.sampleRate, it.peak, if (it.peak == 0) " — SILENT, mic was blocked" else ""
            )
        }
        when {
            reason != StopReason.SEND -> {
                (take as? Take.WavFileTake)?.file?.delete()
                if (reason == StopReason.DISCARD_SILENT) {
                    EventLog.add(tag = EventLog.AUDIO, message = "take discarded — no speech detected ($summary)")
                    DetectionLog.add(BlueUploader.result(UploadOutcome.SILENT))
                    handsFreeLoop.noteSilentTake()
                } else {
                    // A user's cancel is deliberate — not a silent take — and
                    // it is also "stop listening for now": brake the loop.
                    EventLog.add(tag = EventLog.AUDIO, message = "take discarded by $stopOrigin ($summary)")
                    handsFreeLoop.pause("canceled by $stopOrigin")
                }
            }
            take == null -> {
                EventLog.error(tag = EventLog.AUDIO, message = "recording lost: the recorder returned nothing")
                if (ServiceStatus.current.mode == ServiceMode.BLUE) {
                    takePipeline.reportUpload(BlueUploader.result(UploadOutcome.RECORDING_FAILED), startOrigin, atLimit)
                }
            }
            take is Take.WavFileTake -> EventLog.add(tag = EventLog.AUDIO, message = "recording saved: ${take.file.name} ($summary)")
            take is Take.BlobTake -> {
                EventLog.add(tag = EventLog.AUDIO, message = "take ready: ${take.bytes.size / 1024} KB ${take.mime} ($summary)")
                takePipeline.sendTake(take, result, startOrigin, atLimit, conversation)
            }
        }
    }

    /**
     * Back to IDLE: closes the call link unless "keep call mode" holds it,
     * resumes silence. [callLinkReleaseDelayMs] defers only the route
     * teardown — state, attenuator and UI reset right away — so a stop
     * beep still sounding over the link finishes first.
     */
    fun resetToIdle(callLinkReleaseDelayMs: Long = 0) {
        mainHandler.removeCallbacks(timerTick)
        mainHandler.removeCallbacks(limitWarning)
        mainHandler.removeCallbacks(limitStop)
        captureLead?.let { mainHandler.removeCallbacks(it) }
        captureLead = null
        linkSettle?.let { mainHandler.removeCallbacks(it) }
        linkSettle = null
        currentGate = null
        ServiceStatus.setMicLevel(null)
        musicAttenuator.end(MusicAttenuator.Reason.TAKE) // every way a take closes lands here
        ServiceStatus.update {
            it.copy(phase = Phase.IDLE, currentFile = null, startedAtElapsed = 0L, startedBy = null, secondsLeft = null)
        }
        takePipeline.reconcileCallLink(callLinkReleaseDelayMs)
        silentSession.resumeLoop() // silent stream back; the session reports idle (paused)
        // A calibration riding this take's levels has nothing left to measure.
        if (!calibration.capturing()) calibration.stop()
        silentSession.refreshMediaState()
    }

    companion object {
        /** Command label of a take the hands-free loop started itself. */
        private const val HANDS_FREE_COMMAND = "hands-free"
        /** A controller command older than this is not taken as the cause of a start/stop. */
        private const val ORIGIN_MAX_AGE_MS = 3_000L
        /** Blue mode: the earcon and the title countdown start this long before the take limit. */
        private const val LIMIT_WARNING_SECONDS = 15
        /** Capture opens this long after the take-start beep fires, so the beep itself is not in the take. */
        private const val TAKE_BEEP_LEAD_MS = 250L
        /** A just-opened call link settles this long before the start beep — earlier audio can be dropped. */
        private const val CALL_LINK_SETTLE_MS = 400L
        /** The call-link release waits this long after the stop beep ends, so its tail is not clipped. */
        private const val CALL_LINK_DRAIN_MS = 300L
        private const val TIMER_TICK_MS = 1000L
    }
}
