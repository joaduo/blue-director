package com.bluesmart.recorder.audio

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.view.KeyEvent
import com.bluesmart.recorder.log.EventLog

/** How music playing on the phone is quieted while a take records. */
enum class MusicDuckMode(val label: String) {
    OFF("Off"),
    /** Transient may-duck focus: the system lowers the music and restores it alone. */
    DUCK("Duck"),
    /** Transient focus: well-behaved music apps pause, and resume on abandon. */
    PAUSE("Pause"),
}

/** Duck strength for [MusicDuckMode.DUCK]. */
enum class DuckStrength(val label: String) {
    /** The platform's normal duck (~-14 dB): media usage. */
    MEDIUM("Medium"),
    /** Strong duck (~-35 dB): the same request with assistant usage. */
    HIGH("High"),
}

/**
 * Quiets music for the length of a take and while Blue speaks. [begin] at
 * the occasion's start, [end] when it closes — any close: sent, discarded,
 * cancelled or failed. Both are idempotent. Takes and speech are nearly
 * mutually exclusive — a take cuts the speech — but they overlap for a
 * moment at the edges, so each opens its own [Reason] and the music comes
 * back only once every reason let go. Main thread only.
 *
 * [theirMusicPlaying] tells another app's media apart from our own
 * playback, which `isMusicActive` can no longer do. The resume nudge's play
 * key is broadcast and may land on our own armed session instead of theirs
 * — on ours a play would start or send a take — so [nudgeInFlight] stays
 * true for a moment after it is sent and the session drops any play that
 * arrives meanwhile.
 */
class MusicAttenuator(
    context: Context,
    private val theirMusicPlaying: () -> Boolean,
) {

    /** Who asked for the quieting. */
    enum class Reason { TAKE, SPEECH }

    private val audioManager = context.applicationContext.getSystemService(AudioManager::class.java)
    private val handler = Handler(Looper.getMainLooper())

    private var focusRequest: AudioFocusRequest? = null
    private var pausedByUs = false
    private var resumeCheck: Runnable? = null
    /** Reasons still holding the attenuation. */
    private val reasons = mutableSetOf<Reason>()

    val active: Boolean get() = focusRequest != null

    /** Uptime the last resume nudge was sent at, or null. */
    private var nudgeSentAt: Long? = null

    /** A resume play key was just sent — a play reaching our own session now is that key, not the user. */
    val nudgeInFlight: Boolean
        get() = nudgeSentAt?.let { SystemClock.uptimeMillis() - it < NUDGE_WINDOW_MS } ?: false

    /**
     * Applies [mode] if another app's music is playing — our own silent
     * loop no longer holds the media focus, so both can sound at once and
     * only their playback counts.
     * When another reason already quieted the music, this one only
     * registers — the first criterion wins until both let go.
     */
    fun begin(
        reason: Reason,
        mode: MusicDuckMode,
        strength: DuckStrength,
    ) {
        if (mode == MusicDuckMode.OFF) return
        reasons += reason
        if (active) return
        cancelResumeCheck()
        if (!theirMusicPlaying()) return
        when (mode) {
            MusicDuckMode.DUCK -> requestFocus(
                AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK,
                if (strength == DuckStrength.HIGH) AudioAttributes.USAGE_ASSISTANT else AudioAttributes.USAGE_MEDIA,
                "duck ${strength.label.lowercase()}",
            )
            MusicDuckMode.PAUSE -> {
                requestFocus(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT, AudioAttributes.USAGE_MEDIA, "pause")
                pausedByUs = focusRequest != null
            }
            MusicDuckMode.OFF -> Unit
        }
    }

    /** [reason] lets go; the music is restored once none remain. */
    fun end(reason: Reason) {
        reasons -= reason
        if (reasons.isNotEmpty()) return
        restore()
    }

    /** Restores the music: abandons the focus. */
    private fun restore() {
        focusRequest?.let { request ->
            audioManager.abandonAudioFocusRequest(request)
            focusRequest = null
            EventLog.add(tag = EventLog.AUDIO, message = "music: focus abandoned")
            if (pausedByUs) scheduleResumeCheck()
        }
        pausedByUs = false
    }

    fun release() {
        reasons.clear()
        restore()
        cancelResumeCheck()
    }

    private fun requestFocus(gain: Int, usage: Int, what: String) {
        val request = AudioFocusRequest.Builder(gain)
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(usage)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
            )
            // Nothing to react to: the take ignores focus changes.
            .setOnAudioFocusChangeListener { }
            .build()
        val result = audioManager.requestAudioFocus(request)
        if (result == AudioManager.AUDIOFOCUS_REQUEST_GRANTED) {
            focusRequest = request
            EventLog.add(tag = EventLog.AUDIO, message = "music: $what — focus granted")
        } else {
            EventLog.error(tag = EventLog.AUDIO, message = "music: $what — focus request refused ($result)")
        }
    }

    /**
     * PAUSE fallback — and music mode's resume nudge: some players do
     * not resume when the transient focus comes back (or after the call
     * link closes). If nothing plays shortly after, send them a play key.
     */
    fun scheduleResumeCheck() {
        val check = Runnable {
            resumeCheck = null
            // "Resumed by itself" only counts their music — our own silent
            // loop playing again must not suppress the play key.
            if (active || theirMusicPlaying()) {
                EventLog.add(tag = EventLog.AUDIO, message = "music: resumed by itself")
                return@Runnable
            }
            // Sent even with our session armed: a key that lands there is
            // dropped while [nudgeInFlight] — never a silent permanent stop.
            val now = SystemClock.uptimeMillis()
            nudgeSentAt = now
            audioManager.dispatchMediaKeyEvent(
                KeyEvent(now, now, KeyEvent.ACTION_DOWN, KeyEvent.KEYCODE_MEDIA_PLAY, 0)
            )
            audioManager.dispatchMediaKeyEvent(
                KeyEvent(now, now, KeyEvent.ACTION_UP, KeyEvent.KEYCODE_MEDIA_PLAY, 0)
            )
            EventLog.add(tag = EventLog.AUDIO, message = "music: did not resume — sent a play key")
        }
        resumeCheck = check
        handler.postDelayed(check, RESUME_CHECK_MS)
    }

    private fun cancelResumeCheck() {
        resumeCheck?.let { handler.removeCallbacks(it) }
        resumeCheck = null
    }

    companion object {
        private const val RESUME_CHECK_MS = 1_500L
        /** How long a play reaching our session counts as the nudge — the key is delivered synchronously-ish. */
        private const val NUDGE_WINDOW_MS = 1_000L
    }
}
