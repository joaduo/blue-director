package com.bluesmart.recorder.service

import android.Manifest
import android.app.Service
import android.content.Intent
import android.content.SharedPreferences
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.media.AudioManager
import android.media.AudioPlaybackConfiguration
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.SystemClock
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import androidx.core.graphics.drawable.toBitmap
import androidx.media3.common.MediaMetadata
import androidx.media3.common.util.UnstableApi
import androidx.media3.session.MediaSession
import com.bluesmart.recorder.R
import com.bluesmart.recorder.audio.BluetoothMicRoute
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.audio.DiscardSink
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.audio.MusicAttenuator
import com.bluesmart.recorder.audio.OtherAudio
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.BlueCodec
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.ChatView
import com.bluesmart.recorder.blue.MediaKeysRoute
import com.bluesmart.recorder.blue.BlueReplies
import com.bluesmart.recorder.blue.BlueUploader
import com.bluesmart.recorder.blue.DetectionLog
import com.bluesmart.recorder.blue.Earcons
import com.bluesmart.recorder.blue.HandsFree
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.blue.UploadOutcome
import com.bluesmart.recorder.blue.UploadResult
import com.bluesmart.recorder.blue.bitrate
import com.bluesmart.recorder.blue.codec
import com.bluesmart.recorder.blue.env
import com.bluesmart.recorder.blue.handsFree
import com.bluesmart.recorder.blue.lastView
import com.bluesmart.recorder.blue.maxTakeSeconds
import com.bluesmart.recorder.blue.mediaAction
import com.bluesmart.recorder.blue.mediaButtons
import com.bluesmart.recorder.blue.mediaKeysRoute
import com.bluesmart.recorder.blue.muted
import com.bluesmart.recorder.blue.rearmOnReply
import com.bluesmart.recorder.blue.recordDuck
import com.bluesmart.recorder.blue.setFocusRef
import com.bluesmart.recorder.blue.silenceThreshold
import com.bluesmart.recorder.blue.speechDuck
import com.bluesmart.recorder.blue.startOrigins
import com.bluesmart.recorder.blue.thresholdEnabled
import com.bluesmart.recorder.blue.trimPauseMs
import com.bluesmart.recorder.blue.trimSilences
import com.bluesmart.recorder.blue.vadSilenceMs
import com.bluesmart.recorder.log.CommandLog
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.sms.SmsHub
import com.bluesmart.recorder.sms.SmsPrefs
import com.bluesmart.recorder.stt.SttHub
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.distinctUntilChanged
import kotlinx.coroutines.flow.map
import kotlinx.coroutines.launch
import java.io.ByteArrayOutputStream

/**
 * Foreground service that owns media-button routing by acting as a music
 * player: an ExoPlayer loops a bundled silent track so the MediaSession stays
 * the active media session. The loop never takes the audio focus, so arming
 * it never pauses another player's music — the keys stay ours because the
 * session stays "now playing", not because we hold the focus.
 * The session exposes a [RecorderPlayer] wrapper
 * that turns transport commands into [MediaSlot] events, each resolved to a
 * persisted [MediaAction] before running (the Takes settings remap them):
 *
 *   play/pause (watch, headset, card)     -> play_pause slot
 *   previous / next                       -> previous / next slots
 *   card custom buttons                   -> lockscreen_left / right slots
 *   stop, pause while idle (System UI)    -> card dismissal; seek -> logged only
 *
 * The foreground notification is a MediaStyle notification bound to the
 * session, so the system media player (shade + lockscreen) shows title,
 * artwork and controls.
 */
@androidx.annotation.OptIn(UnstableApi::class)
class RecordingMediaService : Service(), RecorderPlayer.Listener {

    companion object {
        const val ACTION_START = "com.bluesmart.recorder.action.START"
        const val ACTION_TOGGLE = "com.bluesmart.recorder.action.TOGGLE"
        /** Discard the take in flight — nothing is transcribed or sent. */
        const val ACTION_CANCEL = "com.bluesmart.recorder.action.CANCEL"
        /** Toggle the measurement-only capture behind the threshold calibration. */
        const val ACTION_CALIBRATE = "com.bluesmart.recorder.action.CALIBRATE"
        const val ACTION_STOP = "com.bluesmart.recorder.action.STOP"
        /** Sent by the UI after the mic selection or "keep call mode" changes. */
        const val ACTION_RECONCILE = "com.bluesmart.recorder.action.RECONCILE"
        /** Chat screen: read one message again ([EXTRA_MESSAGE_ID]). */
        const val ACTION_SPEAK_MESSAGE = "com.bluesmart.recorder.action.SPEAK_MESSAGE"
        /** Stop the reply in flight and interrupt the agent's open turn — the bar's interrupt-and-record, from the UI. */
        const val ACTION_INTERRUPT = "com.bluesmart.recorder.action.INTERRUPT"
        /** Notification panel: read the newest agent reply again (the chat bubble's tap). */
        const val ACTION_REPEAT = "com.bluesmart.recorder.action.REPEAT"
        /** Notification panel: flip the hands-free loop (the bottom bar's hand toggle). */
        const val ACTION_HANDS_FREE = "com.bluesmart.recorder.action.HANDS_FREE"
        /** Notification panel: flip the global mute — every sound of the app (the bottom bar's speaker). */
        const val ACTION_MUTE = "com.bluesmart.recorder.action.MUTE"
        /** Notification panel + app: resend the kept take whose send failed transiently. */
        const val ACTION_RETRY = "com.bluesmart.recorder.action.RETRY"
        /**
         * Notification panel: turn media buttons back on — the panel gives
         * way to the media player. Under music mode it is the local way
         * back to conversation instead.
         */
        const val ACTION_MEDIA_BUTTONS_ON = "com.bluesmart.recorder.action.MEDIA_BUTTONS_ON"
        /** The media notification was swiped away: turn media buttons off — the service keeps running. */
        const val ACTION_MEDIA_BUTTONS_OFF = "com.bluesmart.recorder.action.MEDIA_BUTTONS_OFF"
        /** App: submit [EXTRA_TEXT] as a prompt to the followed conversation — a typed take. */
        const val ACTION_TEXT_PROMPT = "com.bluesmart.recorder.action.TEXT_PROMPT"
        /** Chat screen: drop the queued prompt [EXTRA_TURN_ID] — it never runs. */
        const val ACTION_UNQUEUE_PROMPT = "com.bluesmart.recorder.action.UNQUEUE_PROMPT"
        /** The prompt text of an ACTION_TEXT_PROMPT. */
        const val EXTRA_TEXT = "com.bluesmart.recorder.extra.TEXT"
        /** The turn id of an ACTION_UNQUEUE_PROMPT. */
        const val EXTRA_TURN_ID = "com.bluesmart.recorder.extra.TURN_ID"
        /**
         * Conversation picker: pin the phone to [EXTRA_CONVERSATION]
         * (decoupled — only this phone moves, no global resume); without
         * the extra, couple again and follow the server-current one.
         */
        const val ACTION_FOCUS_CONVERSATION = "com.bluesmart.recorder.action.FOCUS_CONVERSATION"
        /** The ref of an ACTION_FOCUS_CONVERSATION; absent = coupled. */
        const val EXTRA_CONVERSATION = "com.bluesmart.recorder.extra.CONVERSATION"
        /** Optional [ServiceMode] name on any start intent; without it the mode stays as it is. */
        const val EXTRA_MODE = "com.bluesmart.recorder.extra.MODE"
        /** Who sent an ACTION_TOGGLE: [TakeOrigin.APP] or [TakeOrigin.NOTIFICATION]. */
        const val EXTRA_ORIGIN = "com.bluesmart.recorder.extra.ORIGIN"
        const val EXTRA_MESSAGE_ID = "com.bluesmart.recorder.extra.MESSAGE_ID"
        /**
         * On an ACTION_TOGGLE: an idle tap while a reply runs interrupts it
         * first — the bottom bar's interrupt-and-record, decided at tap time.
         */
        const val EXTRA_INTERRUPT = "com.bluesmart.recorder.extra.INTERRUPT"
        private const val ARTWORK_SIZE_PX = 512
        /** The music-mode enter waits this long for queued speech before tearing down anyway. */
        private const val MUSIC_ENTER_GRACE_MS = 10_000L
        /** Holder name for the shared Bluetooth call link. */
        internal const val CALL_LINK_HOLDER = "recorder"
        /** Holder for the link a music-mode interrupt opens to speak. */
        internal const val INTERRUPT_LINK_HOLDER = "interrupt"

    }


    /** The foreground notification and its control panel; the [Host] adapter views the service state. */
    private val notifier: RecorderNotification = RecorderNotification(this, object : RecorderNotification.Host {
        override fun mediaButtonsArmed(): Boolean = silentSession.mediaButtonsArmed()
        override fun currentMetadata(): MediaMetadata = silentSession.currentMetadata()
        override fun mediaSession(): MediaSession? = silentSession.mediaSession
        override fun recordingArtwork(): ByteArray = this@RecordingMediaService.recordingArtwork
        override fun idleArtwork(): ByteArray = this@RecordingMediaService.idleArtwork
        override fun handsFreePref(): Boolean = bluePrefs.handsFree
        override fun hasMicPermission(): Boolean = this@RecordingMediaService.hasMicPermission()
    })

    /** The silent-player session that owns the media buttons; [Host] adapts it to service state. */
    private val sessionHost: SilentMediaSession.Host = object : SilentMediaSession.Host {
        override fun mediaAction(slot: MediaSlot): MediaAction = bluePrefs.mediaAction(slot)
        override fun dispatchMediaSlot(slot: MediaSlot) = mediaRouter.dispatchMediaSlot(slot)
        override fun retryPendingTake() = takePipeline.retryPendingTake()
        override fun noteOrigin(packageName: String, command: String) =
            this@RecordingMediaService.noteOrigin(packageName, command)
        override fun stopOpenTake() = takeCapture.stopOpenTake("media keys off")
        override fun updateNotification() = notifier.update()
        override fun pendingActivityIntent() = notifier.pendingActivityIntent()
        override fun recordingArtwork(): ByteArray = this@RecordingMediaService.recordingArtwork
        override fun idleArtwork(): ByteArray = this@RecordingMediaService.idleArtwork
    }
    private val silentSession by lazy { SilentMediaSession(this, this, sessionHost) }

    /** Media-key dispatch — slot resolution and the per-view action table. */
    private val routerHost: MediaActionRouter.Host = object : MediaActionRouter.Host {
        override fun peekOrigin(): TakeOrigin? = this@RecordingMediaService.peekOrigin()
        override fun consumeOrigin(): TakeOrigin = this@RecordingMediaService.consumeOrigin()
        override fun toggleRecording() = this@RecordingMediaService.toggleRecording()
        override fun stopRecording(reason: StopReason) = this@RecordingMediaService.stopRecording(reason)
        override fun stopAndInterrupt() = this@RecordingMediaService.stopAndInterrupt()
        override fun pauseHandsFree(reason: String) = this@RecordingMediaService.pauseHandsFree(reason)
        override fun stopSelf() = this@RecordingMediaService.stopSelf()
        override fun post(action: Runnable) { mainHandler.post(action) }
        override fun bluePrefs(): BluePrefs = this@RecordingMediaService.bluePrefs
        override fun smsPrefs(): SmsPrefs = this@RecordingMediaService.smsPrefs
        override fun smsHub(): SmsHub = this@RecordingMediaService.smsHub
        override fun sttHub(): SttHub = this@RecordingMediaService.sttHub
        override fun replies(): BlueReplies? = this@RecordingMediaService.replies
    }
    private val mediaRouter = MediaActionRouter(this, routerHost)

    /** The hands-free mic-reopen loop — [Host] adapts it to prefs, route and the take pipeline. */
    private val loopHost: HandsFreeLoop.Host = object : HandsFreeLoop.Host {
        override fun handsFreePref(): Boolean = bluePrefs.handsFree
        override fun mutedPref(): Boolean = bluePrefs.muted
        override fun rearmOnReplyPref(): Boolean = bluePrefs.rearmOnReply
        override fun audioManager(): AudioManager = this@RecordingMediaService.audioManager
        override fun silentLoopPlaying(): Boolean = silentSession.loopPlaying()
        override fun startLoopTake() = takeCapture.startLoopTake()
        override fun postDelayed(action: Runnable, delayMs: Long) {
            mainHandler.postDelayed(action, delayMs)
        }
    }
    private val handsFreeLoop = HandsFreeLoop(loopHost)

    /** The measure-only capture behind threshold calibration. */
    private val calibrationHost: CalibrationCapture.Host = object : CalibrationCapture.Host {
        override fun hasMicPermission(): Boolean = this@RecordingMediaService.hasMicPermission()
        override fun hasBluetoothConnectPermission(): Boolean = this@RecordingMediaService.hasBluetoothConnectPermission()
        override fun bluePrefs(): BluePrefs = this@RecordingMediaService.bluePrefs
        override fun reconcileCallLink() = takePipeline.reconcileCallLink()
    }
    private val calibration = CalibrationCapture(this, calibrationHost)

    /** The blue-mode send path — upload/transcribe/submit plus the call-link reconcile. */
    private val pipeHost: BlueTakePipeline.Host = object : BlueTakePipeline.Host {
        override fun replies(): BlueReplies? = this@RecordingMediaService.replies
        override fun uploader(): BlueUploader = this@RecordingMediaService.uploader
        override fun bluePrefs(): BluePrefs = this@RecordingMediaService.bluePrefs
        override fun hasBluetoothConnectPermission(): Boolean = this@RecordingMediaService.hasBluetoothConnectPermission()
        override fun pauseHandsFree(reason: String) = this@RecordingMediaService.pauseHandsFree(reason)
        override fun resumeHandsFree() = this@RecordingMediaService.resumeHandsFree()
        override fun noteSilentTake() = this@RecordingMediaService.noteSilentTake()
        override fun refreshMediaState() = silentSession.refreshMediaState()
        override fun postDelayed(action: Runnable, delayMs: Long) { mainHandler.postDelayed(action, delayMs) }
    }
    private val takePipeline by lazy { BlueTakePipeline(this, scope, pipeHost) }

    /** The take state machine — capture, gate, timers and origin tracking. */
    private val takeHost: TakeCapture.Host = object : TakeCapture.Host {
        override fun replies(): BlueReplies? = this@RecordingMediaService.replies
        override fun bluePrefs(): BluePrefs = this@RecordingMediaService.bluePrefs
        override fun earcons(): Earcons = this@RecordingMediaService.earcons
        override fun musicAttenuator(): MusicAttenuator = this@RecordingMediaService.musicAttenuator
        override fun silentSession(): SilentMediaSession = silentSession
        override fun calibration(): CalibrationCapture = calibration
        override fun takePipeline(): BlueTakePipeline = takePipeline
        override fun handsFreeLoop(): HandsFreeLoop = handsFreeLoop
        override fun audioManager(): AudioManager = this@RecordingMediaService.audioManager
        override fun mainHandler(): Handler = this@RecordingMediaService.mainHandler
        override fun hasMicPermission(): Boolean = this@RecordingMediaService.hasMicPermission()
        override fun hasBluetoothConnectPermission(): Boolean = this@RecordingMediaService.hasBluetoothConnectPermission()
    }
    private val takeCapture by lazy { TakeCapture(this, takeHost) }

    /** Uploads and spoken reports of blue mode; cancelled when the service stops. */
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val bluePrefs by lazy { BluePrefs(this) }
    private val smsPrefs by lazy { SmsPrefs(this) }
    private val smsHub by lazy { SmsHub.get(this) }
    private val sttHub by lazy { SttHub.get(this) }
    private val uploader by lazy { BlueUploader(this) }
    private var replies: BlueReplies? = null
    /** Take start/stop beeps, shared by recorder and blue takes; the global mute drops them. */
    private val earcons = Earcons(isMuted = { bluePrefs.muted })
    /** Quiets music on the phone for the length of a blue take. */
    private val musicAttenuator by lazy {
        MusicAttenuator(this, handsFreeLoop::otherMusicPlaying)
    }
    private val audioManager by lazy { getSystemService(AudioManager::class.java) }

    /**
     * Playback starting/stopping — our own reply or silent loop included —
     * re-checks the loop, so a settle the callbacks see reopens the mic.
     */
    private val playbackCallback = object : AudioManager.AudioPlaybackCallback() {
        override fun onPlaybackConfigChanged(configs: List<AudioPlaybackConfiguration>) = maybeScheduleLoop()
    }

    /** A call beginning or ending re-checks the same gate. */
    private val modeListener = AudioManager.OnModeChangedListener { maybeScheduleLoop() }

    /** Music mode enter waits for the speech in flight to end before the audio teardown. */
    private var enterPending = false

    /** Deferred music-mode teardown: queued speech gets [MUSIC_ENTER_GRACE_MS], then it goes anyway. */
    private val enterTeardownDeadline = Runnable {
        if (!enterPending) return@Runnable
        enterPending = false
        EventLog.error(tag = EventLog.AUDIO, message = "music mode: speech did not drain in ${MUSIC_ENTER_GRACE_MS / 1000} s — tearing down anyway")
        musicModeTeardown()
    }

    /** The bus follows the server settings while blue mode runs. */
    private val prefsListener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
        when {
            key == "blue_env" || key?.startsWith("blue_server_url_") == true -> replies?.serverChanged()
            key == BluePrefs.KEY_HANDS_FREE -> {
                // A fresh toggle re-arms a paused loop; off just stops reopening.
                handsFreeLoop.clearPaused()
                // The user arming the loop asks for the mic — the one reopen
                // trigger besides the turn's last auto read finishing.
                // Never under mute: the loop is suspended, not owed.
                if (bluePrefs.handsFree && !bluePrefs.muted && !ServiceStatus.current.recording) handsFreeLoop.oweReopen()
                maybeScheduleLoop()
                updateNotification() // the panel's hand toggle
            }
            key == BluePrefs.KEY_MUTED -> {
                replies?.setAppMuted(bluePrefs.muted)
                ServiceStatus.update { it.copy(muted = bluePrefs.muted) }
                // Muting voids an owed reopen: unmuting restores the loop,
                // it never starts a take by itself — the next spoken reply
                // (or a user take) re-arms it.
                if (bluePrefs.muted) handsFreeLoop.clearReopenOwed()
                silentSession.refreshMediaState() // the card's and the panel's mute icons flip
            }
            key == BluePrefs.KEY_SILENCE_THRESHOLD -> {
                // Retunes the gate of a take in flight — the slider cuts live.
                if (bluePrefs.thresholdEnabled) {
                    val rms = bluePrefs.silenceThreshold / 1000f
                    takeCapture.retune(rms)
                    calibration.retune(rms)
                }
            }
            key == BluePrefs.KEY_THRESHOLD_ENABLED -> {
                // On: the slider's level. Off: 0 — every frame is voice, the
                // local filter decides nothing and the server's VAD rules.
                val rms = if (bluePrefs.thresholdEnabled) bluePrefs.silenceThreshold / 1000f else 0f
                takeCapture.retune(rms)
                calibration.retune(rms)
            }
            key == BluePrefs.KEY_MEDIA_BUTTONS -> silentSession.applyMediaButtons(bluePrefs.mediaButtons)
            // A slot remap re-renders the card buttons and the hint live.
            key?.startsWith(BluePrefs.KEY_MEDIA_MAP) == true -> silentSession.refreshMediaState()
        }
    }

    private val mainHandler = Handler(Looper.getMainLooper())
    private val idleArtwork by lazy { renderArtwork(R.drawable.art_idle) }
    private val recordingArtwork by lazy { renderArtwork(R.drawable.art_recording) }

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        if (bluePrefs.mediaButtons) silentSession.initPlayerAndSession()
        // Must be called promptly after startForegroundService(), even if we bail out.
        startForegroundWithType()
        if (!hasMicPermission()) {
            // Without the MICROPHONE FGS type, background recordings would be silent.
            EventLog.error(tag = EventLog.AUDIO, message = "RECORD_AUDIO not granted — open the app, grant it, then start again")
            stopSelf()
            return
        }
        ServiceStatus.update { it.copy(running = true, muted = bluePrefs.muted) }
        EventLog.add(tag = EventLog.AUDIO, message =
            if (bluePrefs.mediaButtons) "service started — silent playback armed, waiting for media commands"
            else "service started — media keys off"
        )
        applyMode(bluePrefs.mode) // a media button can start the service without saying which mode
        // The platform moved the route elsewhere while a hold still stands:
        // re-open right away instead of waiting for the next transition —
        // but a real call (MODE_IN_CALL) owns the route, never fight it.
        CallLink.onLinkLost = {
            if (audioManager.mode != AudioManager.MODE_IN_CALL) {
                mainHandler.post { takePipeline.reconcileCallLink() }
            }
        }
        takePipeline.reconcileCallLink()
        getSharedPreferences("blue_smart_prefs", MODE_PRIVATE).registerOnSharedPreferenceChangeListener(prefsListener)
        // With no focus held, other audio's start/stop and the call modes
        // are what gate the hands-free mic — re-check the loop on each.
        audioManager.registerAudioPlaybackCallback(playbackCallback, mainHandler)
        audioManager.addOnModeChangedListener(ContextCompat.getMainExecutor(this), modeListener)
        // The watch title follows our latest turn and the speech while idle.
        scope.launch {
            ServiceStatus.state.map { it.turnStatus to it.speaking }.distinctUntilChanged().collect {
                if (!ServiceStatus.current.recording) silentSession.refreshMediaState()
            }
        }
        // The notification panel (media buttons off) follows the bus, the
        // take, the turn, the loop's brake and music mode.
        scope.launch {
            ServiceStatus.state
                .map {
                    listOf(
                        it.bus, it.phase, it.turnRunning, it.speaking,
                        it.handsFreePaused, it.mode, it.musicMode, it.mediaButtonsArmed,
                        it.muted,
                    )
                }
                .distinctUntilChanged()
                .collect { updateNotification() }
        }
        // Music mode: the enter teardown waits for the speech in flight
        // to finish.
        scope.launch {
            ServiceStatus.state.map { it.speechPending }.distinctUntilChanged().collect { pending ->
                if (pending || !enterPending) return@collect
                enterPending = false
                mainHandler.removeCallbacks(enterTeardownDeadline)
                musicModeTeardown()
            }
        }
        // Hands-free: every state change re-checks whether the mic may reopen.
        scope.launch {
            ServiceStatus.state.collect {
                maybeScheduleLoop()
            }
        }
        // While Blue speaks, the music is quieted like during a take — the
        // take's criterion unless the split gave speech its own.
        scope.launch {
            ServiceStatus.state.map { it.speaking }.distinctUntilChanged().collect { speaking ->
                if (speaking) {
                    val duck = bluePrefs.speechDuck
                    musicAttenuator.begin(
                        MusicAttenuator.Reason.SPEECH,
                        duck.mode,
                        duck.strength,
                    )
                } else {
                    musicAttenuator.end(MusicAttenuator.Reason.SPEECH)
                }
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        intent?.getStringExtra(EXTRA_MODE)
            ?.let { name -> ServiceMode.entries.firstOrNull { it.name == name } }
            ?.let(::applyMode)
        when (intent?.action) {
            ACTION_TOGGLE -> {
                noteOrigin(intent.getStringExtra(EXTRA_ORIGIN) ?: TakeOrigin.APP, "toggle")
                if (intent.getBooleanExtra(EXTRA_INTERRUPT, false) &&
                    ControlPanel.recordInterrupts(ServiceStatus.current)
                ) {
                    replies?.stopAndInterrupt()
                }
                toggleRecording()
            }
            ACTION_CANCEL -> {
                noteOrigin(intent.getStringExtra(EXTRA_ORIGIN) ?: TakeOrigin.APP, "cancel")
                stopRecording(StopReason.DISCARD_USER)
            }
            ACTION_CALIBRATE -> toggleCalibration()
            ACTION_SPEAK_MESSAGE -> speakMessage(intent.getLongExtra(EXTRA_MESSAGE_ID, -1))
            ACTION_INTERRUPT -> stopAndInterrupt()
            ACTION_REPEAT -> {
                val target = ControlPanel.repeatTarget(BlueChat.state.value.messages)
                if (target != null) speakMessage(target.id) else replies?.repeat()
            }
            ACTION_HANDS_FREE -> {
                EventLog.add(tag = EventLog.AUDIO, message = "hands-free: ${if (bluePrefs.handsFree) "off" else "on"} from the notification")
                bluePrefs.handsFree = !bluePrefs.handsFree // prefsListener does the rest
            }
            ACTION_MUTE -> {
                EventLog.add(tag = EventLog.AUDIO, message = "mute: ${if (bluePrefs.muted) "off" else "on"} from the notification")
                bluePrefs.muted = !bluePrefs.muted // prefsListener does the rest
            }
            ACTION_RETRY -> takePipeline.retryPendingTake()
            ACTION_TEXT_PROMPT -> submitTextPrompt(intent.getStringExtra(EXTRA_TEXT))
            ACTION_UNQUEUE_PROMPT -> intent.getStringExtra(EXTRA_TURN_ID)?.let { replies?.unqueue(it) }
            ACTION_FOCUS_CONVERSATION -> setFocus(intent.getStringExtra(EXTRA_CONVERSATION))
            ACTION_MEDIA_BUTTONS_ON -> {
                // Music mode holds the session released — "media buttons on"
                // is then the local way back to conversation, like a bus
                // interrupt without text.
                if (ServiceStatus.current.musicMode) interruptMusicMode(null)
                else bluePrefs.mediaButtons = true // prefsListener re-arms the session
            }
            ACTION_MEDIA_BUTTONS_OFF -> mediaRouter.dismissMediaButtons("media notification dismissed")
            ACTION_STOP -> stopSelf()
            ACTION_RECONCILE -> takePipeline.reconcileCallLink()
            else -> if (!ServiceStatus.current.recording) silentSession.resumeLoop() // ensure we are the active session
        }
        // A sticky restart would come from the background, where a MICROPHONE
        // foreground service cannot start. Re-arm by opening the app instead.
        return START_NOT_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        if (ServiceStatus.current.recording) stopRecording()
        stopCalibration()
        CallLink.release(CALL_LINK_HOLDER)
        CallLink.release(INTERRUPT_LINK_HOLDER)
        CallLink.onLinkLost = null
        takeCapture.cancelTimers()
        mainHandler.removeCallbacks(enterTeardownDeadline)
        getSharedPreferences("blue_smart_prefs", MODE_PRIVATE).unregisterOnSharedPreferenceChangeListener(prefsListener)
        replies?.stop()
        replies = null
        earcons.release()
        musicAttenuator.release()
        audioManager.unregisterAudioPlaybackCallback(playbackCallback)
        audioManager.removeOnModeChangedListener(modeListener)
        scope.cancel() // an upload still in flight is dropped
        silentSession.releasePlayerAndSession()
        ServiceStatus.update { RecorderState(running = false) }
        ServiceCompat.stopForeground(this, ServiceCompat.STOP_FOREGROUND_REMOVE)
        EventLog.add(tag = EventLog.AUDIO, message = "service stopped")
        super.onDestroy()
    }

    /** Renders an artwork vector to PNG bytes for MediaMetadata. */
    private fun renderArtwork(resId: Int): ByteArray {
        val drawable = ContextCompat.getDrawable(this, resId)!!
        val bitmap = drawable.toBitmap(ARTWORK_SIZE_PX, ARTWORK_SIZE_PX, Bitmap.Config.ARGB_8888)
        return ByteArrayOutputStream().use { out ->
            bitmap.compress(Bitmap.CompressFormat.PNG, 100, out)
            out.toByteArray()
        }
    }

    // ---- RecorderPlayer.Listener ----

    override fun isRecording(): Boolean = ServiceStatus.current.recording

    override fun playNudgeInFlight(): Boolean = musicAttenuator.nudgeInFlight

    /**
     * The play/pause toggle — a play while idle (the card's play button,
     * a watch toggle while reported paused) or a pause while recording
     * (the card's pause button, the same toggle while reported playing).
     * Always the slot's mapped action: the card's transport button is a
     * real control both ways — only [onIdlePause] can be a System UI
     * dismissal gesture.
     */
    override fun onPlayPause() = mediaRouter.dispatchMediaSlot(MediaSlot.PLAY_PAUSE)

    /**
     * A pause while idle — the session reports "paused" then, so System
     * UI renders no pause button to press: a System UI pause means the
     * card is being readied for dismissal (a card is only dismissable
     * while paused), and the buttons close. From anywhere else — a
     * dedicated pause key — it is the toggle's other direction and runs
     * the slot's mapped action like a play.
     */
    override fun onIdlePause() {
        if (peekOrigin()?.fromSystemUi == true) {
            mediaRouter.dismissMediaButtons("media card paused")
        } else {
            mediaRouter.dispatchMediaSlot(MediaSlot.PLAY_PAUSE)
        }
    }

    override fun onOtherCommand(name: String) {
        val origin = consumeOrigin()
        CommandLog.add(this, "command ignored: $name from $origin (recording=${ServiceStatus.current.recording})")
    }

    override fun onPrevious() = mediaRouter.dispatchMediaSlot(MediaSlot.PREVIOUS)

    override fun onNext() = mediaRouter.dispatchMediaSlot(MediaSlot.NEXT)

    /**
     * Transport stop. From System UI it is the media card being dismissed
     * (SystemUI's MediaDataManager.dismissMediaData stops local sessions):
     * only the media buttons go off — the service keeps running and the
     * notification becomes the panel. From anything else: stop & send a take
     * in flight, else ignored.
     */
    override fun onStopCommand() {
        if (peekOrigin()?.fromSystemUi == true) {
            mediaRouter.dismissMediaButtons("media card dismissed")
        } else if (ServiceStatus.current.recording) {
            stopRecording()
        } else {
            onOtherCommand("stop")
        }
    }

    // ---- Take capture (see TakeCapture) ----

    private fun toggleRecording() = takeCapture.toggle()

    private fun stopRecording(reason: StopReason = StopReason.SEND) = takeCapture.stop(reason)

    private fun noteOrigin(packageName: String, command: String) = takeCapture.noteOrigin(packageName, command)

    private fun peekOrigin(): TakeOrigin? = takeCapture.peekOrigin()

    private fun consumeOrigin(): TakeOrigin = takeCapture.consumeOrigin()

    // ---- Blue mode: takes go to the voice server ----

    /**
     * Switches what happens to finished takes. Ignored during a take, so a
     * recording always ends in the mode it started in.
     */
    private fun applyMode(mode: ServiceMode) {
        val state = ServiceStatus.current
        if (!state.running || state.mode == mode) return
        if (state.recording) {
            EventLog.add(tag = EventLog.AUDIO, message = "mode change to ${mode.label} ignored while recording")
            return
        }
        // Leaving blue mode leaves music mode too.
        if (state.musicMode && mode != ServiceMode.BLUE) interruptMusicMode(null)
        // Connecting never opens the mic by itself: the loop starts paused and
        // the first take must come from the user (record button, media keys).
        if (mode == ServiceMode.BLUE) pauseHandsFree("connected — waiting for a first take")
        ServiceStatus.update { it.copy(mode = mode) }
        bluePrefs.mode = mode
        EventLog.add(tag = EventLog.AUDIO, message = "mode: ${mode.label}")
        if (mode == ServiceMode.BLUE) {
            if (replies == null) replies = BlueReplies(this, scope).also {
                it.onAutoReplySpoken = ::onAutoReplySpoken
                it.onTurnEndReplyRead = ::onTurnEndReplyRead
                it.onMusicMode = ::onMusicMode
                it.onConversationSwitch = { pauseHandsFree("conversation switched") }
                it.start()
            }
        } else {
            replies?.stop()
            replies = null
            stopCalibration()
            releaseInterruptLink() // leaving blue mode ends any conversation span
        }
        silentSession.refreshMediaState()
    }

    /**
     * Interrupt the agent's open turns and cut the speech — "parar es
     * parar todo": brakes the loop so no owed reopen fires afterwards.
     */
    private fun stopAndInterrupt() {
        replies?.stopAndInterrupt()
        pauseHandsFree("interrupt")
    }

    /**
     * A chat tap on a message: reads it, or — when it's the one being
     * read — stops the speech. The stop is a "shush", not consent to
     * record: it brakes the loop like STOP_SPEAKING so no take opens
     * right after.
     */
    private fun speakMessage(id: Long) {
        if (replies?.speakMessage(id) == true) pauseHandsFree("stop speaking")
    }

    /**
     * The picker's focus change: the service-owned replies move (chat reset,
     * latest page, hands-free brake) and announce it to the server. A take
     * already recording keeps the ref it captured at its start
     * (the ref [TakeCapture] captured at its start) — it finishes where it was dictated. Outside
     * blue mode only the pref changes; the next start restores it.
     */
    private fun setFocus(ref: String?) {
        val replies = replies
        if (replies != null) replies.setFocus(ref) else bluePrefs.setFocusRef(bluePrefs.env, ref)
    }

    /**
     * A typed prompt from the app's text row: the same bus submit a
     * transcribed take uses, so it lands in the followed conversation and
     * the reply is this phone's. The server queues it behind an open turn;
     * a failed send is logged by [BlueReplies.submitPrompt].
     */
    private fun submitTextPrompt(raw: String?) {
        val text = TextPrompt.clean(raw) ?: return
        val turnId = java.util.UUID.randomUUID().toString().take(8)
        val replies = replies
        if (replies == null) {
            EventLog.error("blue: typed prompt not sent (blue mode off)")
            return
        }
        replies.submitPrompt(text, turnId)
    }

    // ---- Threshold calibration (see CalibrationCapture) ----

    private fun toggleCalibration() = calibration.toggle()

    private fun stopCalibration() = calibration.stop()

    // ---- Hands-free loop (see HandsFreeLoop) ----

    private fun maybeScheduleLoop() = handsFreeLoop.maybeSchedule()

    private fun pauseHandsFree(reason: String) = handsFreeLoop.pause(reason)

    private fun resumeHandsFree() = handsFreeLoop.resume()

    private fun onAutoReplySpoken() = handsFreeLoop.onAutoReplySpoken()

    private fun onTurnEndReplyRead() = handsFreeLoop.onTurnEndReplyRead()

    private fun noteSilentTake() = handsFreeLoop.noteSilentTake()

    // ---- Music mode ----
    //
    // `ServiceStatus.musicMode` is the one flag for "the user gave the
    // audio back to the player": outside it the call link stays held (see
    // reconcileCallLink), inside it the link opens and closes per take.
    // Only the server moves it — the `music_mode` action's enter and
    // interrupt — plus the local media-buttons-on gesture as a stand-in
    // interrupt; every other ambiguity leaves the link alone.
    //
    // A `music_mode` bus event (the secretary's music_mode tool) switches
    // the app between owning the media role and yielding it. Entering
    // releases the call link, any focus we hold and the silent-loop
    // session — the player gets A2DP, the media buttons and its music
    // back; replies keep arriving and rendering but are not spoken, and
    // the hands-free loop never reopens the mic. The interrupt event
    // reverses it and speaks its text over the call link, which then
    // stays open for the whole conversation span — every later reply
    // takes the same channel instead of re-deciding while the headset
    // flips routes. Going back to the music after an interruption is the
    // agent's call — a new enter.

    private fun onMusicMode(action: String?, text: String?) {
        when (action) {
            "enter" -> enterMusicMode()
            "interrupt" -> interruptMusicMode(text)
            else -> EventLog.error(tag = EventLog.AUDIO, message = "music mode: unknown action ${action ?: "?"}")
        }
    }

    private fun enterMusicMode() {
        val state = ServiceStatus.current
        if (state.musicMode || state.mode != ServiceMode.BLUE) return
        EventLog.add(tag = EventLog.AUDIO, message = "music mode: on — the player gets the audio route and the media keys")
        ServiceStatus.update { it.copy(musicMode = true) }
        replies?.setMusicMode(true)
        // A take in flight ends the usual way, like the media-buttons toggle.
        if (state.recording) takeCapture.stopOpenTake("music mode")
        stopCalibration() // a measurement can hold the call link too
        // What was already queued to be said — the agent's confirmation —
        // finishes first; then the audio teardown runs.
        if (replies?.speechPendingNow() == true) {
            enterPending = true
            mainHandler.postDelayed(enterTeardownDeadline, MUSIC_ENTER_GRACE_MS)
        } else {
            musicModeTeardown()
        }
    }

    /**
     * Drops the call link, any focus we hold and the silent-loop session —
     * the app stops being "now playing" and the player gets everything
     * back. If nothing plays shortly after, the fallback play key nudges it.
     */
    private fun musicModeTeardown() {
        CallLink.release(INTERRUPT_LINK_HOLDER)
        CallLink.release(CALL_LINK_HOLDER)
        musicAttenuator.release()
        if (silentSession.mediaButtonsArmed()) silentSession.releasePlayerAndSession()
        musicAttenuator.scheduleResumeCheck()
        silentSession.refreshMediaState()
    }

    private fun interruptMusicMode(text: String?) {
        if (!ServiceStatus.current.musicMode) {
            // Already in conversation — an interrupt only speaks.
            if (!text.isNullOrBlank()) speakInterrupt(text)
            return
        }
        EventLog.add(tag = EventLog.AUDIO, message = "music mode: off" + (text?.let { " — $it" } ?: ""))
        enterPending = false
        mainHandler.removeCallbacks(enterTeardownDeadline)
        ServiceStatus.update { it.copy(musicMode = false) }
        replies?.setMusicMode(false)
        // Re-arm the silent-loop session — only if the pref still wants it.
        if (bluePrefs.mediaButtons && !silentSession.mediaButtonsArmed()) silentSession.initPlayerAndSession()
        if (!text.isNullOrBlank()) speakInterrupt(text) else acquireInterruptLink()
        takePipeline.reconcileCallLink()
        silentSession.refreshMediaState()
    }

    /**
     * Opens the call link for the conversation span that follows an
     * interrupt — held until the next music-mode enter so the
     * interruption and every reply after it take the same channel
     * instead of re-deciding per message while the headset flips
     * routes. [onOpen] runs once the open resolves (immediately when
     * there is no Bluetooth route to wait for).
     */
    private fun acquireInterruptLink(onOpen: ((Boolean) -> Unit)? = null) {
        val device = MicPicker.resolveDevice(this)
        if (!MicPicker.isBluetoothMic(device) || !hasBluetoothConnectPermission()) {
            onOpen?.invoke(false)
            return
        }
        CallLink.acquire(this, INTERRUPT_LINK_HOLDER, device!!) { ok ->
            if (!ok) EventLog.error(tag = EventLog.AUDIO, message = "music mode: call link failed — audio stays on the configured output")
            onOpen?.invoke(ok)
        }
    }

    /**
     * The interrupt's message: said over the call link — once it opens,
     * only call audio reaches the headset.
     */
    private fun speakInterrupt(text: String) {
        acquireInterruptLink { replies?.interrupt(text) }
    }

    /**
     * Ends the interrupt's conversation-span hold. When "keep call mode"
     * wants the link anyway it first adopts the route under its own
     * holder, so ending the span never drops and re-opens it.
     */
    private fun releaseInterruptLink() {
        if (!CallLink.isHeldBy(INTERRUPT_LINK_HOLDER)) return
        if (takePipeline.keepCallModeWanted() && CallLink.state != BluetoothMicRoute.State.CLOSED) {
            // "Keep call mode" adopts the open route under its own holder,
            // so ending the span never drops and re-opens it — retain
            // covers the saved mic momentarily missing from the live list.
            val device = MicPicker.resolveDevice(this)
            if (device != null) CallLink.acquire(this, CALL_LINK_HOLDER, device) {}
            else CallLink.retain(CALL_LINK_HOLDER)
        }
        CallLink.release(INTERRUPT_LINK_HOLDER)
        takePipeline.reconcileCallLink()
    }

    private fun hasMicPermission() = ContextCompat.checkSelfPermission(
        this, Manifest.permission.RECORD_AUDIO
    ) == PackageManager.PERMISSION_GRANTED

    private fun hasBluetoothConnectPermission() =
        Build.VERSION.SDK_INT < 31 || ContextCompat.checkSelfPermission(
            this, Manifest.permission.BLUETOOTH_CONNECT
        ) == PackageManager.PERMISSION_GRANTED

    // ---- Foreground notification ----

    private fun createNotificationChannel() = notifier.createChannel()

    private fun startForegroundWithType() = notifier.startForegroundWithType()

    private fun updateNotification() = notifier.update()

    /** Session activity intent — also the notification's content intent. */
    private fun pendingActivityIntent() = notifier.pendingActivityIntent()
}
