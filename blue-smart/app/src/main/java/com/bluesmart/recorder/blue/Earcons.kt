package com.bluesmart.recorder.blue

import android.media.AudioManager
import android.media.ToneGenerator
import com.bluesmart.recorder.audio.BluetoothMicRoute
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.log.EventLog

/**
 * Short tones: a take is near its length limit, a reply arrived, or a
 * turn got no reply — plus the take start/stop beeps, sine pulses
 * rendered by [BeepSynth] to match the voice server. Media stream while
 * the Bluetooth call link is closed, so a headset mic does not record
 * them (the phone mic may); the call stream while it is up, because
 * only call audio reaches the headset then.
 */
class Earcons(
    /** Beep output; injectable so a test can check which spec each event selects. */
    private val playBeep: (BeepSpec) -> Unit = { BeepSynth.play(it) },
    /** The app's global mute: every earcon drops while it is on. */
    private val isMuted: () -> Boolean = { false },
) {

    private val tones: ToneGenerator? = try {
        ToneGenerator(AudioManager.STREAM_MUSIC, VOLUME)
    } catch (e: RuntimeException) { // no audio hardware available right now
        report("earcons unavailable: ${e.message}")
        null
    }

    /**
     * Call-stream tones for when the link is up. A ToneGenerator fixes
     * its stream at construction, so this second one is built lazily the
     * first time a tone needs it.
     */
    private var callTones: ToneGenerator? = null

    /** A take's capture really opened (after any Bluetooth connect wait). */
    fun takeStarted() {
        if (!isMuted()) playBeep(BeepSynth.spec(BeepSynth.START))
    }

    /**
     * A take's capture closed; played before the take is saved or uploaded.
     * Returns how long the beep keeps sounding — 0 when muted — so the
     * caller can hold the call link up until the tail drained.
     */
    fun takeStopped(): Long {
        if (isMuted()) return 0
        val spec = BeepSynth.spec(BeepSynth.STOP)
        playBeep(spec)
        return BeepSynth.durationMs(spec)
    }

    fun limitWarning() = play(ToneGenerator.TONE_PROP_BEEP2, 300)

    fun replyArrived() = play(ToneGenerator.TONE_PROP_ACK, 250)

    fun noReply() = play(ToneGenerator.TONE_PROP_NACK, 400)

    private fun play(tone: Int, ms: Int) {
        if (isMuted()) return
        val generator = if (CallLink.state == BluetoothMicRoute.State.OPEN) {
            callTones ?: try {
                ToneGenerator(AudioManager.STREAM_VOICE_CALL, VOLUME).also { callTones = it }
            } catch (e: RuntimeException) { // no audio hardware available right now
                report("call earcons unavailable: ${e.message}")
                null
            }
        } else {
            tones
        }
        try {
            generator?.startTone(tone, ms)
        } catch (e: RuntimeException) { // the audio HAL can drop a tone mid-life
            report("earcon failed: ${e.message}")
        }
    }

    fun release() {
        for (t in listOf(tones, callTones)) {
            try {
                t?.release()
            } catch (e: RuntimeException) {
                report("earcons release failed: ${e.message}")
            }
        }
        callTones = null
        BeepSynth.release()
    }

    /** EventLog needs android.util.Log, which unit tests only stub. */
    private fun report(message: String) {
        try {
            EventLog.error(tag = EventLog.AUDIO, message = message)
        } catch (_: RuntimeException) {
        }
    }

    private companion object {
        const val VOLUME = 70
    }
}
