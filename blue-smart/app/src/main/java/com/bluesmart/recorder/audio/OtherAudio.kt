package com.bluesmart.recorder.audio

import android.media.AudioAttributes
import android.media.AudioManager

/**
 * What is sounding on the device that is not ours. With the silent loop no
 * longer holding the audio focus, another app's music can play at the same
 * time as it — so [AudioManager.isMusicActive], true as long as our own
 * loop plays, can no longer tell "their music" from "our silence".
 * Feeds [MusicAttenuator] only — whether there is their music to duck or
 * pause, and whether a paused player came back by itself. The hands-free
 * loop does not read it: it reopens over their music.
 */
object OtherAudio {

    /** Usages that count as "the other player's music" for ducking/pausing and the resume check. */
    private val MEDIA_USAGES = setOf(
        AudioAttributes.USAGE_MEDIA,
        AudioAttributes.USAGE_GAME,
        AudioAttributes.USAGE_UNKNOWN,
    )

    /**
     * True while media-like audio plays that we cannot attribute to
     * ourselves. The public playback configuration exposes no owner, so the
     * matching configs are counted against [ownStreams] — how many of them
     * we know are ours (the playing silent loop is exactly one). Counting
     * can only err toward "theirs" when one of our tracks misses the list —
     * and toward nothing when it shows twice, which a single AudioTrack
     * never does.
     */
    fun mediaPlaying(audioManager: AudioManager, ownStreams: Int): Boolean = try {
        audioManager.activePlaybackConfigurations.count { config ->
            config.audioAttributes.usage in MEDIA_USAGES
        } > ownStreams
    } catch (e: RuntimeException) {
        false
    }
}
