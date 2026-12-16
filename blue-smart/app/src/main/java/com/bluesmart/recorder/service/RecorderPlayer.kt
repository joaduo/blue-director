package com.bluesmart.recorder.service

import androidx.media3.common.C
import androidx.media3.common.ForwardingSimpleBasePlayer
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.Player
import androidx.media3.common.util.UnstableApi
import com.bluesmart.recorder.log.EventLog
import com.google.common.util.concurrent.Futures
import com.google.common.util.concurrent.ListenableFuture

/**
 * Player handed to the MediaSession. It wraps the ExoPlayer that loops the
 * silent track and turns every transport command into recorder actions.
 *
 * Why at the player level: Garmin Connect, the lockscreen widget and
 * Bluetooth controllers call play()/pause()/skipTo*() on the session. Media3
 * maps those straight to player calls and never invokes
 * MediaSession.Callback.onMediaButtonEvent, so this is the one place every
 * input path goes through.
 *
 * Reported state: idle looks "paused", recording looks "playing" — the
 * card's transport button then means record while idle and stop & send
 * while recording, the same way the watch's play/pause toggle maps to one
 * [MediaSlot.PLAY_PAUSE] slot whose mapped action decides what it does.
 * (An idle card is also the state System UI can dismiss — a stray System
 * UI pause still means "close" instead of record: the service decides in
 * onIdlePause, since only it knows the sender.)
 * The report follows the recorder, not the physical silent stream: a
 * physical pause underneath (the player never holds the audio focus, so
 * a transient one is rare) must not change what the next toggle means.
 */
@UnstableApi
class RecorderPlayer(
    private val exoPlayer: Player,
    private val listener: Listener,
    private val metadataProvider: () -> MediaMetadata,
) : ForwardingSimpleBasePlayer(exoPlayer) {

    interface Listener {
        fun isRecording(): Boolean
        /** A music resume play key was just broadcast — a play now is that key, not a control. */
        fun playNudgeInFlight(): Boolean
        /** The [MediaSlot.PLAY_PAUSE] slot — the watch/headset toggle and the card's transport button. */
        fun onPlayPause()
        /**
         * A pause while idle — reported paused, so the card shows no pause
         * button: a stray pause key, or System UI readying the card for
         * dismissal (the service tells them apart by the sender).
         */
        fun onIdlePause()
        fun onOtherCommand(name: String)
        /** The [MediaSlot.PREVIOUS] slot. */
        fun onPrevious()
        /** The [MediaSlot.NEXT] slot. */
        fun onNext()
        /** Transport stop — also how System UI reports its media card being dismissed. */
        fun onStopCommand()
    }

    private companion object {
        /** Fake 3-item queue so "previous" and "next" are always available. */
        const val FAKE_QUEUE_SIZE = 3
        const val CURRENT_INDEX = 1

        val EXTRA_COMMANDS = Player.Commands.Builder()
            .addAll(
                Player.COMMAND_SEEK_TO_PREVIOUS,
                Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM,
                Player.COMMAND_SEEK_TO_NEXT,
                Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM,
                Player.COMMAND_PLAY_PAUSE,
                Player.COMMAND_STOP,
            )
            .build()
    }

    /** Whether the last getState() found the silent stream paused while idle. */
    private var wasDesynced = false

    /** Re-reads recording state and metadata (title, timer, artwork). */
    fun refresh() = invalidateState()

    override fun getState(): State {
        val base = super.getState()
        val commands = base.availableCommands.buildUpon()
            .addAll(EXTRA_COMMANDS)
            // No scrubbing: the 2 s silent loop is not meaningful to the user.
            .remove(Player.COMMAND_SEEK_IN_CURRENT_MEDIA_ITEM)
            .build()
        val metadata = metadataProvider()
        val playlist = (0 until FAKE_QUEUE_SIZE).map { index ->
            MediaItemData.Builder(/* uid= */ "blue-smart-$index")
                .setMediaItem(MediaItem.Builder().setMediaId("blue-smart-$index").build())
                .setMediaMetadata(metadata)
                .setDurationUs(C.TIME_UNSET)
                .setIsSeekable(false)
                .build()
        }
        val recording = listener.isRecording()
        reportDesync(base, recording)
        return base.buildUpon()
            .setAvailableCommands(commands)
            .setPlaylist(playlist)
            .setCurrentMediaItemIndex(CURRENT_INDEX)
            .setContentPositionMs(0)
            .setRepeatMode(Player.REPEAT_MODE_OFF)
            // Logical state, not the stream's: paused = idle, playing =
            // recording. The card's transport button is a real control
            // both ways (record / stop & send), and an idle — paused —
            // card is the one System UI offers to dismiss. Whatever
            // physically pauses the silent loop — reporting it would
            // turn the next watch toggle into a plain "resume" that
            // never records.
            .setPlayWhenReady(recording, Player.PLAY_WHEN_READY_CHANGE_REASON_USER_REQUEST)
            .setPlaybackState(Player.STATE_READY)
            .setPlaybackSuppressionReason(Player.PLAYBACK_SUPPRESSION_REASON_NONE)
            .build()
    }

    /** Whether the silent stream is physically playing underneath. */
    private fun physicallyPlaying(state: State): Boolean =
        state.playWhenReady &&
            state.playbackState == Player.STATE_READY &&
            state.playbackSuppressionReason == Player.PLAYBACK_SUPPRESSION_REASON_NONE

    /**
     * Idle but the stream is not actually playing underneath: the
     * reported state ignores that, so toggles keep meaning "record" —
     * log the degraded mode once per edge so it stays diagnosable.
     */
    private fun reportDesync(base: State, recording: Boolean) {
        val desynced = !recording && !physicallyPlaying(base)
        if (desynced == wasDesynced) return
        wasDesynced = desynced
        if (desynced) {
            EventLog.add(tag = EventLog.AUDIO, message =
                "session desync: silent stream paused while idle — toggles still record"
            )
        } else {
            EventLog.debug(tag = EventLog.AUDIO, message = "session resync: silent stream playing again")
        }
    }

    override fun handleSetPlayWhenReady(playWhenReady: Boolean): ListenableFuture<*> {
        val recording = listener.isRecording()
        when {
            // The other player's resume nudge landed here: never a take.
            playWhenReady && listener.playNudgeInFlight() -> {
                if (!recording) exoPlayer.play()
                listener.onOtherCommand("play (music resume nudge)")
            }
            // A pause while idle — reported paused, so the card has no
            // pause button: a stray pause key or System UI's dismissal.
            !playWhenReady && !recording -> listener.onIdlePause()
            // A play while recording — reported playing, so the card has
            // no play button either: a stray resume request, logged only.
            playWhenReady && recording -> listener.onOtherCommand("play (already recording)")
            // The toggle: a play while idle or a pause while recording —
            // one slot, the mapped action decides (record / stop & send).
            else -> listener.onPlayPause()
        }
        return Futures.immediateVoidFuture()
    }

    override fun handleStop(): ListenableFuture<*> {
        listener.onStopCommand()
        return Futures.immediateVoidFuture()
    }

    /** Previous/next go to the listener; other seeks are logged only. The silent track never moves. */
    override fun handleSeek(
        mediaItemIndex: Int,
        positionMs: Long,
        seekCommand: Int,
    ): ListenableFuture<*> {
        when (seekCommand) {
            Player.COMMAND_SEEK_TO_PREVIOUS, Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM -> listener.onPrevious()
            Player.COMMAND_SEEK_TO_NEXT, Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM -> listener.onNext()
            else -> listener.onOtherCommand(seekCommandName(seekCommand))
        }
        return Futures.immediateVoidFuture()
    }

    private fun seekCommandName(command: Int): String = when (command) {
        Player.COMMAND_SEEK_TO_PREVIOUS -> "previous"
        Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM -> "previous item"
        Player.COMMAND_SEEK_TO_NEXT -> "next"
        Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM -> "next item"
        Player.COMMAND_SEEK_BACK -> "rewind"
        Player.COMMAND_SEEK_FORWARD -> "fast forward"
        Player.COMMAND_SEEK_TO_DEFAULT_POSITION -> "seek to default"
        Player.COMMAND_SEEK_IN_CURRENT_MEDIA_ITEM -> "seek in item"
        Player.COMMAND_SEEK_TO_MEDIA_ITEM -> "seek to item"
        else -> "seek command $command"
    }
}
