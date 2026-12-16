package com.bluesmart.recorder.ui.blue.handsfree

import android.app.Application
import android.content.Context
import android.content.Intent
import android.content.SharedPreferences
import androidx.core.content.ContextCompat
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.bluesmart.recorder.audio.DuckStrength
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.audio.MusicDuckMode
import com.bluesmart.recorder.blue.BlueCodec
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.Detection
import com.bluesmart.recorder.blue.DetectionLog
import com.bluesmart.recorder.blue.MediaKeysRoute
import com.bluesmart.recorder.blue.OriginClass
import com.bluesmart.recorder.blue.QuickPanel
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.blue.bitrate
import com.bluesmart.recorder.blue.bottomButtons
import com.bluesmart.recorder.blue.codec
import com.bluesmart.recorder.blue.duckSplit
import com.bluesmart.recorder.blue.duckStrength
import com.bluesmart.recorder.blue.env
import com.bluesmart.recorder.blue.handsFree
import com.bluesmart.recorder.blue.maxTakeSeconds
import com.bluesmart.recorder.blue.mediaButtons
import com.bluesmart.recorder.blue.mediaKeysRoute
import com.bluesmart.recorder.blue.mediaMap
import com.bluesmart.recorder.blue.musicDuckMode
import com.bluesmart.recorder.blue.muted
import com.bluesmart.recorder.blue.quickSections
import com.bluesmart.recorder.blue.rearmOnReply
import com.bluesmart.recorder.blue.setMediaAction
import com.bluesmart.recorder.blue.silenceThreshold
import com.bluesmart.recorder.blue.speakDuckMode
import com.bluesmart.recorder.blue.speakDuckStrength
import com.bluesmart.recorder.blue.startOrigins
import com.bluesmart.recorder.blue.thresholdEnabled
import com.bluesmart.recorder.blue.trimPauseMs
import com.bluesmart.recorder.blue.trimSilences
import com.bluesmart.recorder.blue.vadSilenceMs
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.service.MediaAction
import com.bluesmart.recorder.service.MediaSlot
import com.bluesmart.recorder.service.MicLevel
import com.bluesmart.recorder.service.RecorderState
import com.bluesmart.recorder.service.RecordingMediaService
import com.bluesmart.recorder.service.ServiceMode
import com.bluesmart.recorder.service.ServiceStatus
import com.bluesmart.recorder.service.TextPrompt
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlin.math.roundToInt

/** The audio settings — same defaults and ranges as the web client's settings store. */
data class HandsFreeState(
    /** The loop — the VAD (end the take when quiet) is implicit in it. */
    val handsFree: Boolean = false,
    /** The single silence window: ends a voiced take, discards a voiceless one. */
    val vadSilenceMs: Int = BluePrefs.DEFAULT_VAD_SILENCE_MS,
    val rearmOnReply: Boolean = false,
    /** Music on the phone while a take records: off, duck or pause. */
    val musicDuckMode: MusicDuckMode = MusicDuckMode.OFF,
    val duckStrength: DuckStrength = DuckStrength.MEDIUM,
    /** On: Blue's speech gets its own criterion; off: it shares the take's. */
    val duckSplit: Boolean = false,
    /** The speech criterion when [duckSplit] is on. */
    val speakDuckMode: MusicDuckMode = MusicDuckMode.OFF,
    val speakDuckStrength: DuckStrength = DuckStrength.MEDIUM,
    val thresholdEnabled: Boolean = true,
    val silenceThreshold: Int = BluePrefs.DEFAULT_SILENCE_THRESHOLD,
    val trimSilences: Boolean = true,
    val trimPauseMs: Int = BluePrefs.DEFAULT_TRIM_PAUSE_MS,
    /** Media-button interception through the silent-loop session. */
    val mediaButtons: Boolean = true,
    /** Which chat view the media keys drive — AUTO follows the last-opened view. */
    val mediaKeysRoute: MediaKeysRoute = MediaKeysRoute.AUTO,
    /** The media-key slot→action remap — every control, any action. */
    val mediaMap: Map<MediaSlot, MediaAction> = emptyMap(),
    /** Server environment in use ("dev" / "beta") — the header's env dropdown. */
    val env: String = "",
    val micOptions: List<MicPicker.MicOption> = emptyList(),
    val mic: MicPicker.MicOption? = null,
    val keepCallMode: Boolean = false,
    val codec: BlueCodec = BlueCodec.OPUS,
    val bitrate: Int = BluePrefs.DEFAULT_BITRATE,
    /** Seconds; 0 = no limit. */
    val maxTakeSeconds: Int = BluePrefs.DEFAULT_MAX_TAKE_SECONDS,
    val startOrigins: Set<OriginClass> = OriginClass.entries.toSet(),
    /** Quick toggles the bottom row shows next to the record button. */
    val bottomButtons: Set<BottomBarButton> = BottomBarButton.entries.toSet(),
    /** Sections pinned into the Blue view's quick settings; empty hides its gear button. */
    val quickSections: Set<QuickSection> = QuickSection.entries.filter { it.quickDefault }.toSet(),
    /** The app's global mute — every sound off; recording and sending keep working. */
    val muted: Boolean = false,
)

class HandsFreeViewModel(app: Application) : AndroidViewModel(app) {
    private val context get() = getApplication<Application>()
    private val prefs = BluePrefs(app)
    private val sharedPrefs = context.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)

    val recorder: StateFlow<RecorderState> = ServiceStatus.state

    /** Per-frame mic level of the open take or of the calibration meter; null while idle. */
    val micLevel: StateFlow<MicLevel?> = ServiceStatus.micLevel

    /** Recent takes' detection verdicts (on-device + the server VAD's). */
    val detections: StateFlow<List<Detection>> = DetectionLog.entries

    private val _state = MutableStateFlow(
        HandsFreeState(
            handsFree = prefs.handsFree,
            vadSilenceMs = prefs.vadSilenceMs,
            rearmOnReply = prefs.rearmOnReply,
            musicDuckMode = prefs.musicDuckMode,
            duckStrength = prefs.duckStrength,
            duckSplit = prefs.duckSplit,
            speakDuckMode = prefs.speakDuckMode,
            speakDuckStrength = prefs.speakDuckStrength,
            thresholdEnabled = prefs.thresholdEnabled,
            silenceThreshold = prefs.silenceThreshold,
            trimSilences = prefs.trimSilences,
            trimPauseMs = prefs.trimPauseMs,
            mediaButtons = prefs.mediaButtons,
            mediaKeysRoute = prefs.mediaKeysRoute,
            mediaMap = prefs.mediaMap(),
            env = prefs.env,
            keepCallMode = MicPicker.keepCallMode(app),
            codec = prefs.codec,
            bitrate = prefs.bitrate,
            maxTakeSeconds = prefs.maxTakeSeconds,
            startOrigins = prefs.startOrigins,
            bottomButtons = prefs.bottomButtons,
            quickSections = prefs.quickSections(QuickPanel.BLUE),
            muted = prefs.muted,
        )
    )
    val state: StateFlow<HandsFreeState> = _state.asStateFlow()

    /**
     * The audio settings may also change from the Audio screen; the service
     * turns hands-free off on a spoken "stop".
     */
    private val prefsListener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
        when {
            key == BluePrefs.KEY_ENV -> _state.update { it.copy(env = prefs.env) }
            key == BluePrefs.KEY_HANDS_FREE -> _state.update { it.copy(handsFree = prefs.handsFree) }
            key == BluePrefs.KEY_MUTED -> _state.update { it.copy(muted = prefs.muted) }
            key == BluePrefs.KEY_MEDIA_BUTTONS -> _state.update { it.copy(mediaButtons = prefs.mediaButtons) }
            key == BluePrefs.KEY_MEDIA_KEYS_ROUTE -> _state.update { it.copy(mediaKeysRoute = prefs.mediaKeysRoute) }
            key?.startsWith(BluePrefs.KEY_MEDIA_MAP) == true ->
                _state.update { it.copy(mediaMap = prefs.mediaMap()) }
            key == BluePrefs.KEY_MAX_TAKE -> _state.update { it.copy(maxTakeSeconds = prefs.maxTakeSeconds) }
            key == BluePrefs.KEY_START_ORIGINS -> _state.update { it.copy(startOrigins = prefs.startOrigins) }
            key == BluePrefs.KEY_BOTTOM_BUTTONS -> _state.update { it.copy(bottomButtons = prefs.bottomButtons) }
            BluePrefs.isQuickPinKey(key) ->
                _state.update { it.copy(quickSections = prefs.quickSections(QuickPanel.BLUE)) }
        }
    }

    init {
        sharedPrefs.registerOnSharedPreferenceChangeListener(prefsListener)
        refreshMicOptions()
        // Calibration ratchet: while the measurement runs, the slider
        // follows the loudest frame seen — it can only climb, never drop,
        // so a manual move down re-baselines it mid-session.
        viewModelScope.launch {
            micLevel.collect { level ->
                if (level != null && ServiceStatus.current.calibrating) {
                    val measured = (level.rms * 1000).roundToInt()
                        .coerceIn(BluePrefs.SILENCE_THRESHOLD_RANGE)
                    if (measured > _state.value.silenceThreshold) setSilenceThreshold(measured)
                }
            }
        }
    }

    override fun onCleared() {
        sharedPrefs.unregisterOnSharedPreferenceChangeListener(prefsListener)
        stopCalibration()
        super.onCleared()
    }

    /** Starts the service in blue mode if needed, then starts or stops a take. */
    fun toggleRecording() = sendToService(RecordingMediaService.ACTION_TOGGLE, "toggle recording")

    /** The header's connection dot: arms the service in blue mode, or stops it. */
    fun toggleService() {
        if (ServiceStatus.current.blue) {
            context.stopService(Intent(context, RecordingMediaService::class.java))
        } else {
            sendToService(RecordingMediaService.ACTION_START, "start service")
        }
    }

    /**
     * The record button while a reply is in flight: interrupt the agent's
     * turn, then open the take — the reply's
     * tail would end up in the recording otherwise.
     */
    fun interruptAndRecord() {
        sendToService(RecordingMediaService.ACTION_INTERRUPT, "interrupt the reply")
        toggleRecording()
    }

    /** Discards the take in flight — nothing is transcribed or sent. */
    fun cancelRecording() = sendToService(RecordingMediaService.ACTION_CANCEL, "cancel the take")

    /** Resends the kept take whose send failed — same as the notification's retry. */
    fun retryFailedTake() = sendToService(RecordingMediaService.ACTION_RETRY, "resend the failed take")

    fun setHandsFree(on: Boolean) {
        prefs.handsFree = on
        _state.update { it.copy(handsFree = on) }
    }

    /**
     * The global mute: every sound of the app off — hands-free is not
     * cleared, only suspended until unmute (the pref listener mirrors
     * the flag back into the state).
     */
    fun setMuted(on: Boolean) {
        prefs.muted = on
        _state.update { it.copy(muted = on) }
    }

    /** Off frees watch/headset keys for other apps; the service keeps running. */
    fun setMediaButtons(on: Boolean) {
        // Music mode holds the session released: "on" is then the local
        // way back to conversation — the service interrupts it itself.
        if (on && ServiceStatus.current.musicMode) {
            sendToService(RecordingMediaService.ACTION_MEDIA_BUTTONS_ON, "reclaim the media role")
            return
        }
        prefs.mediaButtons = on
        _state.update { it.copy(mediaButtons = on) }
    }

    /** Which chat view the media keys drive — the armed flag stays global; only the routing moves. */
    fun setMediaKeysRoute(route: MediaKeysRoute) {
        prefs.mediaKeysRoute = route
        _state.update { it.copy(mediaKeysRoute = route) }
    }

    /** Remaps a media-key slot; the running service applies it live. */
    fun setMediaAction(slot: MediaSlot, action: MediaAction) {
        prefs.setMediaAction(slot, action)
        _state.update { it.copy(mediaMap = prefs.mediaMap()) }
    }

    /** The running service hears the env change and reconnects on its own. */
    fun setEnv(env: String) {
        prefs.env = env
        _state.update { it.copy(env = env) }
    }

    fun setThresholdEnabled(on: Boolean) {
        prefs.thresholdEnabled = on
        _state.update { it.copy(thresholdEnabled = on) }
    }

    fun setTrimSilences(on: Boolean) {
        prefs.trimSilences = on
        _state.update { it.copy(trimSilences = on) }
    }

    fun setVadSilenceMs(ms: Int) {
        prefs.vadSilenceMs = ms
        _state.update { it.copy(vadSilenceMs = ms) }
    }

    fun setRearmOnReply(on: Boolean) {
        prefs.rearmOnReply = on
        _state.update { it.copy(rearmOnReply = on) }
    }

    fun setMusicDuckMode(mode: MusicDuckMode) {
        prefs.musicDuckMode = mode
        _state.update { it.copy(musicDuckMode = mode) }
    }

    fun setDuckStrength(strength: DuckStrength) {
        prefs.duckStrength = strength
        _state.update { it.copy(duckStrength = strength) }
    }

    fun setDuckSplit(on: Boolean) {
        prefs.duckSplit = on
        _state.update { it.copy(duckSplit = on) }
    }

    fun setSpeakDuckMode(mode: MusicDuckMode) {
        prefs.speakDuckMode = mode
        _state.update { it.copy(speakDuckMode = mode) }
    }

    fun setSpeakDuckStrength(strength: DuckStrength) {
        prefs.speakDuckStrength = strength
        _state.update { it.copy(speakDuckStrength = strength) }
    }

    fun setSilenceThreshold(threshold: Int) {
        prefs.silenceThreshold = threshold
        _state.update { it.copy(silenceThreshold = threshold) }
    }

    fun setTrimPauseMs(ms: Int) {
        prefs.trimPauseMs = ms
        _state.update { it.copy(trimPauseMs = ms) }
    }

    /** Devices or another screen's choices may have changed meanwhile. */
    fun onResume() {
        refreshMicOptions()
        _state.update { it.copy(keepCallMode = MicPicker.keepCallMode(context)) }
    }

    private fun refreshMicOptions() {
        val options = MicPicker.listOptions(context)
        val selected = options[MicPicker.selectedIndex(context, options)]
        _state.update { it.copy(micOptions = options, mic = selected) }
    }

    fun selectMic(option: MicPicker.MicOption) {
        _state.update { it.copy(mic = option) }
        if (MicPicker.saveSelection(context, option)) reconcileServiceMic()
    }

    fun setKeepCallMode(enabled: Boolean) {
        MicPicker.setKeepCallMode(context, enabled)
        _state.update { it.copy(keepCallMode = enabled) }
        reconcileServiceMic()
    }

    /** Lets a running service open/close the headset call link for the new settings. */
    private fun reconcileServiceMic() {
        if (!ServiceStatus.current.running) return
        context.startService(
            Intent(context, RecordingMediaService::class.java)
                .setAction(RecordingMediaService.ACTION_RECONCILE)
        )
    }

    fun setCodec(codec: BlueCodec) {
        prefs.codec = codec
        _state.update { it.copy(codec = codec) }
    }

    fun setBitrate(bitrate: Int) {
        prefs.bitrate = bitrate
        _state.update { it.copy(bitrate = bitrate) }
    }

    fun setMaxTakeSeconds(seconds: Int) {
        prefs.maxTakeSeconds = seconds
        _state.update { it.copy(maxTakeSeconds = seconds) }
    }

    fun setStartOrigin(origin: OriginClass, allowed: Boolean) {
        val origins = if (allowed) prefs.startOrigins + origin else prefs.startOrigins - origin
        prefs.startOrigins = origins
        _state.update { it.copy(startOrigins = origins) }
    }

    /** Shows or hides a quick toggle on the bottom row. */
    fun setBottomButton(button: BottomBarButton, shown: Boolean) {
        val buttons = if (shown) state.value.bottomButtons + button else state.value.bottomButtons - button
        prefs.bottomButtons = buttons
        _state.update { it.copy(bottomButtons = buttons) }
    }

    /**
     * Toggles the measurement-only capture: while it runs the mic feeds the
     * level meter and the ratchet raises the threshold to the loudest level
     * heard; toggling again closes the mic and keeps the value.
     */
    fun toggleCalibration() = sendToService(RecordingMediaService.ACTION_CALIBRATE, "toggle calibration")

    /** Ends a running measurement — leaving the view or closing the settings. */
    fun stopCalibration() {
        if (ServiceStatus.current.calibrating) {
            sendToService(RecordingMediaService.ACTION_CALIBRATE, "stop calibration")
        }
    }

    /** Submits a typed prompt to the followed conversation, like a transcribed take. */
    fun sendTextPrompt(text: String) {
        val prompt = TextPrompt.clean(text) ?: return
        sendToService(RecordingMediaService.ACTION_TEXT_PROMPT, "send the typed prompt", text = prompt)
    }

    private fun sendToService(action: String, what: String, text: String? = null) {
        try {
            ContextCompat.startForegroundService(
                context,
                Intent(context, RecordingMediaService::class.java)
                    .setAction(action)
                    .putExtra(RecordingMediaService.EXTRA_MODE, ServiceMode.BLUE.name)
                    .putExtra(RecordingMediaService.EXTRA_ORIGIN, TakeOrigin.APP)
                    .apply { if (text != null) putExtra(RecordingMediaService.EXTRA_TEXT, text) }
            )
        } catch (e: Exception) {
            EventLog.error("could not $what: ${e.message}")
        }
    }
}
