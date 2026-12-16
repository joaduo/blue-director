package com.bluesmart.recorder.service

import android.media.AudioManager
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.audio.OtherAudio
import com.bluesmart.recorder.log.EventLog

/**
 * With "hands-free" on, the mic reopens by itself once the turn's
 * last reply was auto-read to the end and nothing else is in
 * flight — speech → take → send → reply → speech, without touching
 * the screen (the web client's VoiceModeButton).
 * [micReopenOwed] is what can wake it at all: a reopen is owed only
 * by the turn's LAST auto read finishing (ReplySpeaker flags it at
 * `turn_end`; the last queued, in-flight or already-read reply of
 * the turn counts) — or by the user arming the toggle. A bare
 * message arrival owes nothing: a reply suppressed from speech
 * (`__QUIET__`/`__WAIT_ON__` directives, a mute, a disallowed
 * source, a dead engine), a manual bubble read, a repeat and a
 * read cut short all leave no debt and the mic stays shut.
 * [handsFreePaused] is the brake: entering blue mode (connecting), a
 * conversation switch, a user cancel, an explicit stop, an agent
 * interrupt, a silent take (one try — no voice inside the silence
 * window) or a transient send failure; any user-started take — or a
 * manual resend — resumes.
 * Separately, [armed] keeps the mic closed while a call owns the
 * route — that gate lifts by itself once the mode callback sees it free
 * again, without braking the loop. Another app's music does not gate
 * it: hands-free wins over their music (staying quiet while it plays
 * is music mode's job) — the reopened take ducks/pauses it per the
 * "Music ducking" setting, and a silent listen window brakes the loop
 * like any silent take.
 *
 * [Host] is the service back-channel: preferences, the audio route and
 * the take pipeline.
 */
internal class HandsFreeLoop(
    private val host: Host,
) {
    interface Host {
        fun handsFreePref(): Boolean
        fun mutedPref(): Boolean
        fun rearmOnReplyPref(): Boolean
        fun audioManager(): AudioManager
        /** Our own silent stream — excluded from the "other music" probe. */
        fun silentLoopPlaying(): Boolean
        /** Opens the loop's own take — tagged as hands-free, not a user take. */
        fun startLoopTake()
        fun postDelayed(action: Runnable, delayMs: Long)
    }

    /** Hands-free: the mic-reopen loop paused — a user take wakes it again. */
    private var handsFreePaused = false
    /**
     * Hands-free: the mic owes a reopen once everything settles — owed
     * only by the turn's LAST auto read running to completion (the reply
     * flagged at `turn_end`), or by the user arming the loop itself.
     * Paid by the next take, voided by a brake. A manual bubble read, a
     * repeat, a read cut short and a reply suppressed from speech
     * (quiet directive, mute, disallowed source, dead engine) never
     * create the debt.
     */
    private var micReopenOwed = false
    /** A reopen-the-mic tick is already queued on the main handler. */
    private var loopPending = false

    /** A fresh toggle re-arms a paused loop; off just stops reopening. */
    fun clearPaused() {
        handsFreePaused = false
        ServiceStatus.update { it.copy(handsFreePaused = false) }
    }

    /** The user arming the loop asks for the mic. */
    fun oweReopen() {
        micReopenOwed = true
    }

    /** The debt is paid by the next take, or voided by a mute or a brake. */
    fun clearReopenOwed() {
        micReopenOwed = false
    }

    /** May the loop reopen the mic right now? (web: the `scheduleLoop` gate.) */
    private fun armed(): Boolean {
        val state = ServiceStatus.current
        return state.blue &&
            host.handsFreePref() &&
            micReopenOwed &&
            !host.mutedPref() &&
            !handsFreePaused &&
            !state.musicMode &&
            !state.recording &&
            !state.calibrating &&
            !state.speaking &&
            !state.speechPending &&
            !state.uploading &&
            !state.turnRunning &&
            micFreeForLoop()
    }

    /**
     * The call-route guard: a communication mode only counts as taken when
     * our own call link is not holding it — a real phone call keeps the mic
     * closed. Other players' audio is deliberately not read here.
     */
    private fun micFreeForLoop(): Boolean =
        host.audioManager().mode == AudioManager.MODE_NORMAL || CallLink.active

    /** Another app's media is playing (for MusicAttenuator) — our own silent loop contributes the one known stream. */
    fun otherMusicPlaying(): Boolean =
        OtherAudio.mediaPlaying(host.audioManager(), if (host.silentLoopPlaying()) 1 else 0)

    /** Reopens the mic shortly after the state settles — an owed reply read, take sent, turn done. */
    fun maybeSchedule() {
        if (loopPending || !armed()) return
        loopPending = true
        host.postDelayed(Runnable {
            loopPending = false
            if (!armed()) return@Runnable
            host.startLoopTake()
        }, LOOP_REOPEN_MS)
    }

    /** The loop stops reopening the mic — "parar es parar todo". */
    fun pause(reason: String) {
        micReopenOwed = false // braking the loop voids an owed reopen too
        if (!host.handsFreePref() || handsFreePaused) return
        EventLog.add(tag = EventLog.AUDIO, message = "hands-free: paused ($reason)")
        handsFreePaused = true
        ServiceStatus.update { it.copy(handsFreePaused = true) }
    }

    /** A user take restarts the loop. */
    fun resume() {
        if (handsFreePaused) {
            handsFreePaused = false
            ServiceStatus.update { it.copy(handsFreePaused = false) }
        }
    }

    /**
     * An auto-enqueued reply just began playing through TTS — the
     * "rearm when agent replies" trigger: lifts a paused loop. The
     * reopen debt itself is only owed by [onTurnEndReplyRead]; manual
     * reads (bubble taps, repeats) never reach here, and a reply that
     * never sounds (quiet directive, mute, disallowed source) doesn't
     * either.
     */
    fun onAutoReplySpoken() = maybeRearm()

    /**
     * The turn's LAST auto read ran to completion — the one reply event
     * that owes the mic a reopen (the arming rule). A read cut short
     * never completes: it owes nothing.
     */
    fun onTurnEndReplyRead() {
        micReopenOwed = true
        maybeSchedule()
    }

    /**
     * "Rearm when agent replies": a reply meant for this phone — and actually
     * heard — lifts a paused loop; clearing the brake is all it takes, the
     * mic reopens once the reply is read, by the normal settle. Never while
     * a take is open, and never with the toggle off — `handsFreePaused`
     * only exists under it.
     */
    private fun maybeRearm() {
        if (!handsFreePaused || !host.rearmOnReplyPref()) return
        if (ServiceStatus.current.recording) return
        EventLog.add(tag = EventLog.AUDIO, message = "hands-free: re-armed by an agent reply")
        resume()
    }

    /** A take with no voice pauses the loop on the first try — no voice means you are done. */
    fun noteSilentTake() = pause("silent take")

    companion object {
        /** Hands-free: delay before the mic reopens after a reply/take settles (web: 400 ms). */
        private const val LOOP_REOPEN_MS = 400L
    }
}
