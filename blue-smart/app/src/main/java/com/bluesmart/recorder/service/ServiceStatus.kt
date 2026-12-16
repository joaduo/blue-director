package com.bluesmart.recorder.service

import com.bluesmart.recorder.blue.BusState
import com.bluesmart.recorder.blue.UploadResult
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update

/**
 * Recorder state machine phases:
 *
 *   IDLE -> [CONNECTING (Bluetooth mic, call link not open yet)] -> RECORDING -> IDLE
 */
enum class Phase { IDLE, CONNECTING, RECORDING }

/** What the service does with a finished take. */
enum class ServiceMode(val label: String) {
    /** Saves a WAV file (Recorder screen). */
    RECORDER("recorder"),
    /** Encodes in memory and uploads to the voice server (blue screen). */
    BLUE("blue"),
}

data class RecorderState(
    val running: Boolean = false,
    val mode: ServiceMode = ServiceMode.RECORDER,
    val phase: Phase = Phase.IDLE,
    /** Label of the take being captured (the WAV file name in recorder mode), null until capture starts. */
    val currentFile: String? = null,
    /** SystemClock.elapsedRealtime() when the current take started, 0 if idle. */
    val startedAtElapsed: Long = 0L,
    /** Blue mode: uploads in flight. */
    val uploads: Int = 0,
    /** Blue mode: outcome of the most recent take. */
    val lastUpload: UploadResult? = null,
    /**
     * Blue mode: the last take's send failed transiently — its blob is kept
     * in memory and the notification/app offer a manual resend.
     */
    val retryPending: Boolean = false,
    /** Who started the current take ("com.garmin…", "app", …); null when idle. */
    val startedBy: String? = null,
    /** Blue mode: seconds left before the take stops by itself; null when no limit is close. */
    val secondsLeft: Int? = null,
    /** Blue mode: connection to the secretary's event bus. */
    val bus: BusState = BusState.OFFLINE,
    /** Why the bus is offline, if known. */
    val busError: String? = null,
    /** Blue mode: a reply or status phrase is being read aloud. */
    val speaking: Boolean = false,
    /** Blue mode: the chat message being read, if any (status phrases have none). */
    val speakingMessageId: Long? = null,
    /** Blue mode: where our latest turn is ("Sent…", "Thinking…", first words of the reply). */
    val turnStatus: String? = null,
    /**
     * Blue mode: a turn this phone started is still waiting for or
     * receiving an answer in the followed conversation — a queued prompt
     * waits, it does not count.
     */
    val turnRunning: Boolean = false,
    /** Blue mode: the hands-free loop stopped reopening the mic until a take restarts it. */
    val handsFreePaused: Boolean = false,
    /** Blue mode: speech is queued for the phone's TTS even if nothing is uttered yet. */
    val speechPending: Boolean = false,
    /**
     * Blue mode: music mode — the app yielded the media role (call link,
     * silent loop, media buttons); replies show in the chat but are not
     * spoken and the hands-free loop never reopens the mic.
     */
    val musicMode: Boolean = false,
    /**
     * The silent-loop session that owns the media buttons is up — the
     * effective state behind the "media buttons" pref, which music mode
     * also releases while it holds the media role.
     */
    val mediaButtonsArmed: Boolean = false,
    /**
     * Blue mode: the threshold calibration is armed — the mic is open only
     * to measure (or the flag rides a real take's levels). Never a take.
     */
    val calibrating: Boolean = false,
    /**
     * The app's global mute (pref `blue_muted`): nothing is spoken and no
     * earcon plays. An armed hands-free loop stays selected but suspended
     * — the mic never reopens by itself while it lasts.
     */
    val muted: Boolean = false,
) {
    val uploading: Boolean get() = uploads > 0

    /** Armed in blue mode: takes go to the voice server. */
    val blue: Boolean get() = running && mode == ServiceMode.BLUE

    /** Waiting for the Bluetooth call link before capture starts. */
    val connecting: Boolean get() = phase == Phase.CONNECTING

    /**
     * True for CONNECTING and RECORDING, so the session already reports
     * "paused" while connecting and the next toggle means stop / cancel.
     */
    val recording: Boolean get() = phase != Phase.IDLE
}

/** Live level of the take in flight — one entry per audio frame (hands-free meter). */
data class MicLevel(
    /** Last frame's RMS (0-1). */
    val rms: Float,
    /** The gate's effective voice threshold right now (adaptive). */
    val enterRms: Float,
    /** Whether the frame counted as voice (hysteresis included). */
    val voice: Boolean,
    /**
     * Silence accumulated toward the VAD's cutoff: the post-voice run, or
     * the whole stretch since the take opened while it stays voiceless.
     */
    val quietMs: Long,
    /** The cutoff [quietMs] approaches (the single silence window); 0 when no VAD runs. */
    val quietLimitMs: Long,
    /** The take's VAD has heard voice already — the cut goes from discard to send. */
    val vadVoiced: Boolean,
    /** The gate's ambient noise estimate — the calibrate button's input. */
    val floorRms: Float,
    /** Frames come from the calibration meter, not a take — nothing is kept or sent. */
    val measuring: Boolean = false,
)

/** Shared service state (single process) observed by the UI. */
object ServiceStatus {
    private val _state = MutableStateFlow(RecorderState())
    val state: StateFlow<RecorderState> = _state.asStateFlow()

    private val _micLevel = MutableStateFlow<MicLevel?>(null)
    /**
     * Per-frame mic level of the open take; null while idle. Updated at
     * the audio-frame cadence, so it stays out of [RecorderState] — only
     * the hands-free meter collects it.
     */
    val micLevel: StateFlow<MicLevel?> = _micLevel.asStateFlow()

    /** Current snapshot. */
    val current: RecorderState get() = _state.value

    fun update(transform: (RecorderState) -> RecorderState) = _state.update(transform)

    fun setMicLevel(level: MicLevel?) {
        _micLevel.value = level
    }
}
