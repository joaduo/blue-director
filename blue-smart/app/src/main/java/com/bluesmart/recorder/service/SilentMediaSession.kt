package com.bluesmart.recorder.service

import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.os.Bundle
import android.os.SystemClock
import android.view.KeyEvent
import androidx.core.content.IntentCompat
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.session.CommandButton
import androidx.media3.session.MediaController
import androidx.media3.session.MediaSession
import androidx.media3.session.SessionCommand
import androidx.media3.session.SessionResult
import com.bluesmart.recorder.R
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.log.EventLog
import com.google.common.util.concurrent.Futures
import com.google.common.util.concurrent.ListenableFuture

/**
 * The silent-player session that owns the media buttons: an ExoPlayer loops
 * a bundled silent track so the MediaSession stays the active media session
 * and the keys route to the app. The [RecorderPlayer] listener is the service
 * itself; [Host] adapts the rest of the service state the session consults.
 */
@androidx.annotation.OptIn(UnstableApi::class)
internal class SilentMediaSession(
    private val service: Service,
    private val listener: RecorderPlayer.Listener,
    private val host: Host,
) {
    interface Host {
        fun mediaAction(slot: MediaSlot): MediaAction
        fun dispatchMediaSlot(slot: MediaSlot)
        fun retryPendingTake()
        fun noteOrigin(packageName: String, command: String)
        /** A take in flight ends the usual way when the keys turn off mid-take. */
        fun stopOpenTake()
        fun updateNotification()
        fun pendingActivityIntent(): PendingIntent
        fun recordingArtwork(): ByteArray
        fun idleArtwork(): ByteArray
    }

    private var exoPlayer: ExoPlayer? = null
    private var recorderPlayer: RecorderPlayer? = null
    var mediaSession: MediaSession? = null
        private set
    private var notificationController: ListenableFuture<MediaController>? = null

    /** The silent-loop session that owns the media buttons is up. */
    fun mediaButtonsArmed(): Boolean = mediaSession != null

    /** Ensure we are the active session — used when a foreign intent arrives. */
    fun resumeLoop() {
        exoPlayer?.play()
    }

    fun pauseLoop() {
        exoPlayer?.pause()
    }

    /** Whether the physical silent stream is playing right now. */
    fun loopPlaying(): Boolean = exoPlayer?.isPlaying == true

    fun initPlayerAndSession() {
        val exo = ExoPlayer.Builder(service).build()
        exo.setAudioAttributes(
            AudioAttributes.Builder()
                .setUsage(C.USAGE_MEDIA)
                .setContentType(C.AUDIO_CONTENT_TYPE_MUSIC)
                .build(),
            // The loop never claims the audio focus: arming the media
            // buttons must not pause another player's music. Only the
            // session keeps the keys routed to us; a take's duck/pause
            // still governs the other player's sound via MusicAttenuator.
            /* handleAudioFocus= */ false
        )
        exo.setMediaItem(MediaItem.fromUri("rawresource:///${R.raw.silence}"))
        exo.repeatMode = Player.REPEAT_MODE_ONE
        exo.addListener(object : Player.Listener {
            override fun onPlayWhenReadyChanged(playWhenReady: Boolean, reason: Int) {
                EventLog.debug(tag = EventLog.AUDIO, message = "silent stream playWhenReady=$playWhenReady (reason $reason)")
                // With no focus held, PLAY_WHEN_READY_CHANGE_REASON_AUDIO_FOCUS_LOSS
                // can no longer fire — another app's music never pauses
                // the silent loop (nor the hands-free mic).
            }
        })
        exo.prepare()
        // Media buttons re-enabled in the middle of an app take: the session
        // reports "playing" (a take is open) and the silent stream stays
        // paused, like after startRecording() pauses it.
        if (!ServiceStatus.current.recording) exo.play()

        val wrapper = RecorderPlayer(exo, listener, ::currentMetadata)
        mediaSession = MediaSession.Builder(service, wrapper)
            .setCallback(sessionCallback)
            .setSessionActivity(host.pendingActivityIntent())
            .setMediaButtonPreferences(mediaButtons())
            .build()
        exoPlayer = exo
        recorderPlayer = wrapper
        ServiceStatus.update { it.copy(mediaButtonsArmed = true) }
        connectNotificationController()
    }

    /**
     * MediaSessionService normally connects an internal controller that decides
     * which custom buttons the platform session exposes. We use a plain Service
     * (to keep the MICROPHONE foreground type), so connect an equivalent one.
     * Without it the Record/Hands-free buttons never reach the lockscreen widget.
     */
    private fun connectNotificationController() {
        val session = mediaSession ?: return
        val hints = Bundle().apply { putBoolean(MEDIA_NOTIFICATION_CONTROLLER_HINT, true) }
        notificationController = MediaController.Builder(service, session.token)
            .setConnectionHints(hints)
            .buildAsync()
    }

    /**
     * The "media buttons" preference: on arms the silent-loop session that
     * captures watch/headset/widget buttons; off releases it so the system
     * can hand them to another app. Only the capture path changes — the
     * service, the replies and the chat keep running either way, and record
     * taps from the app or the notification still reach the service's toggle.
     */
    fun applyMediaButtons(enabled: Boolean) {
        if (enabled == mediaButtonsArmed()) return
        // Music mode holds the session released; the pref is honored on exit.
        if (enabled && ServiceStatus.current.musicMode) return
        if (enabled) {
            EventLog.add(tag = EventLog.AUDIO, message = "media keys: on — silent playback armed")
            initPlayerAndSession()
        } else {
            EventLog.add(tag = EventLog.AUDIO, message = "media keys: off — media session released")
            // A take in flight ends the usual way: it is sent, saved or
            // discarded exactly as if the user had stopped it.
            host.stopOpenTake()
            releasePlayerAndSession()
        }
        refreshMediaState()
    }

    /** Reverse of [initPlayerAndSession]; also used by the service's onDestroy. */
    fun releasePlayerAndSession() {
        notificationController?.let { MediaController.releaseFuture(it) }
        notificationController = null
        mediaSession?.release()
        mediaSession = null
        recorderPlayer?.release()
        recorderPlayer = null
        exoPlayer?.release()
        exoPlayer = null
        ServiceStatus.update { it.copy(mediaButtonsArmed = false) }
    }

    private val sessionCallback = object : MediaSession.Callback {
        override fun onConnect(
            session: MediaSession,
            controller: MediaSession.ControllerInfo
        ): MediaSession.ConnectionResult {
            if (session.isMediaNotificationController(controller)) {
                EventLog.debug(tag = EventLog.AUDIO, message = "notification controller connected (publishes custom buttons)")
            } else {
                EventLog.debug(tag = EventLog.AUDIO, message = "controller connected: ${controller.packageName}")
            }
            val sessionCommands = MediaSession.ConnectionResult.DEFAULT_SESSION_COMMANDS
                .buildUpon()
                .add(COMMAND_SLOT_LEFT)
                .add(COMMAND_SLOT_RIGHT)
                .add(COMMAND_RETRY)
                .build()
            return MediaSession.ConnectionResult.AcceptedResultBuilder(session)
                .setAvailableSessionCommands(sessionCommands)
                .setMediaButtonPreferences(mediaButtons())
                .build()
        }

        override fun onCustomCommand(
            session: MediaSession,
            controller: MediaSession.ControllerInfo,
            customCommand: SessionCommand,
            args: Bundle
        ): ListenableFuture<SessionResult> {
            val sender = senderOf(session, controller)
            EventLog.add(tag = EventLog.AUDIO, message = "custom command ${customCommand.customAction} from $sender")
            host.noteOrigin(sender, "custom ${customCommand.customAction.substringAfterLast('.')}")
            when (customCommand.customAction) {
                COMMAND_SLOT_LEFT.customAction -> host.dispatchMediaSlot(MediaSlot.LOCKSCREEN_LEFT)
                COMMAND_SLOT_RIGHT.customAction -> host.dispatchMediaSlot(MediaSlot.LOCKSCREEN_RIGHT)
                COMMAND_RETRY.customAction -> host.retryPendingTake()
            }
            return Futures.immediateFuture(SessionResult(SessionResult.RESULT_SUCCESS))
        }

        /**
         * Logs which controller (Garmin Connect, System UI, ...) sent each player
         * command, and remembers it as the origin of the start/stop it causes.
         */
        @Deprecated("Logging and origin tracking")
        override fun onPlayerCommandRequest(
            session: MediaSession,
            controller: MediaSession.ControllerInfo,
            playerCommand: Int
        ): Int {
            val sender = senderOf(session, controller)
            EventLog.add(tag = EventLog.AUDIO, message = "player command $playerCommand from $sender")
            host.noteOrigin(sender, playerCommandName(playerCommand))
            @Suppress("DEPRECATION")
            return super.onPlayerCommandRequest(session, controller, playerCommand)
        }

        /**
         * Key events (wired/BT headset buttons, `adb shell cmd media_session
         * dispatch`) are only logged here. Returning false lets Media3 turn them
         * into player commands, which reach [RecorderPlayer] like every other path.
         */
        override fun onMediaButtonEvent(
            session: MediaSession,
            controllerInfo: MediaSession.ControllerInfo,
            intent: Intent
        ): Boolean {
            val event = IntentCompat.getParcelableExtra(
                intent, Intent.EXTRA_KEY_EVENT, KeyEvent::class.java
            )
            if (event != null && event.action == KeyEvent.ACTION_DOWN) {
                EventLog.add(tag = EventLog.AUDIO, message = "media key: ${KeyEvent.keyCodeToString(event.keyCode)} from ${controllerInfo.packageName}")
                host.noteOrigin(controllerInfo.packageName, KeyEvent.keyCodeToString(event.keyCode))
            }
            return false
        }
    }

    /** Who really sent a command: System UI's arrive as our notification controller. */
    private fun senderOf(session: MediaSession, controller: MediaSession.ControllerInfo): String =
        TakeOrigin.senderPackage(controller.packageName, session.isMediaNotificationController(controller))

    /**
     * Custom buttons shown in the system media widget next to play/pause:
     * the two lockscreen slots render their mapped action's icon and name —
     * a `none` slot emits no button. The conditional "Retry send" stays
     * unmanaged: it appears while a send is pending, as today.
     */
    private fun mediaButtons(): List<CommandButton> {
        return buildList {
            cardButton(MediaSlot.LOCKSCREEN_LEFT, COMMAND_SLOT_LEFT)?.let(::add)
            if (ServiceStatus.current.retryPending) {
                add(
                    CommandButton.Builder(CommandButton.ICON_UNDEFINED)
                        .setDisplayName("Retry send")
                        .setCustomIconResId(R.drawable.ic_refresh)
                        .setSessionCommand(COMMAND_RETRY)
                        .build()
                )
            }
            cardButton(MediaSlot.LOCKSCREEN_RIGHT, COMMAND_SLOT_RIGHT)?.let(::add)
        }
    }

    /** The card button of [slot], or null when its mapped action is [MediaAction.NONE]. */
    private fun cardButton(slot: MediaSlot, command: SessionCommand): CommandButton? {
        val state = ServiceStatus.current
        val action = host.mediaAction(slot)
        val icon = action.icon(state) ?: return null
        return CommandButton.Builder(CommandButton.ICON_UNDEFINED)
            .setDisplayName(action.displayName(state))
            .setCustomIconResId(icon)
            .setSessionCommand(command)
            .build()
    }

    fun currentMetadata(): MediaMetadata {
        val state = ServiceStatus.current
        val recording = state.recording
        return MediaMetadata.Builder()
            .setTitle(MediaTitle.of(state, elapsedSeconds()))
            .setArtist(
                when {
                    !mediaButtonsArmed() -> if (state.musicMode) "music mode" else "media keys off"
                    else -> watchHint(state)
                }
            )
            .setArtworkData(
                if (recording) host.recordingArtwork() else host.idleArtwork(),
                MediaMetadata.PICTURE_TYPE_FRONT_COVER
            )
            .setIsPlayable(true)
            .setIsBrowsable(false)
            .build()
    }

    /**
     * The artist line of the media card and the watch's hint: what each
     * transport key does under the current mapping — slots mapped to
     * [MediaAction.NONE] contribute nothing.
     */
    private fun watchHint(state: RecorderState): String {
        val hints = linkedMapOf(
            MediaSlot.PLAY_PAUSE to "Play",
            MediaSlot.NEXT to "Next",
            MediaSlot.PREVIOUS to "Previous",
        ).mapNotNull { (slot, name) ->
            host.mediaAction(slot).hintLabel(state)?.let { "$name: $it" }
        }
        return if (hints.isEmpty()) "media keys mapped" else hints.joinToString(" · ")
    }

    private fun elapsedSeconds(): Long {
        val started = ServiceStatus.current.startedAtElapsed
        return if (started == 0L) 0 else (SystemClock.elapsedRealtime() - started) / 1000
    }

    /** Pushes recording state to the session (metadata, buttons) and the notification. */
    fun refreshMediaState() {
        recorderPlayer?.refresh()
        mediaSession?.setMediaButtonPreferences(mediaButtons())
        host.updateNotification()
    }

    private fun playerCommandName(command: Int): String = when (command) {
        Player.COMMAND_PLAY_PAUSE -> "play/pause"
        Player.COMMAND_STOP -> "stop"
        Player.COMMAND_SEEK_TO_PREVIOUS, Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM -> "previous"
        Player.COMMAND_SEEK_TO_NEXT, Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM -> "next"
        else -> "command $command"
    }

    companion object {
        /**
         * Session commands behind the custom media-widget buttons — named
         * by card position, never by the mapped action they currently run.
         */
        private val COMMAND_SLOT_LEFT = SessionCommand("com.bluesmart.recorder.SLOT_LEFT", Bundle.EMPTY)
        private val COMMAND_SLOT_RIGHT = SessionCommand("com.bluesmart.recorder.SLOT_RIGHT", Bundle.EMPTY)
        private val COMMAND_RETRY = SessionCommand("com.bluesmart.recorder.RETRY", Bundle.EMPTY)

        /**
         * Connection hint Media3 uses to recognise its own notification
         * controller (see MediaSessionImpl.isMediaNotificationController). Only
         * that controller's commands and buttons are published to the platform
         * session that System UI (shade + lockscreen) reads.
         */
        private const val MEDIA_NOTIFICATION_CONTROLLER_HINT =
            "androidx.media3.session.MediaNotificationManager"
    }
}
