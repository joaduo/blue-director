package com.bluesmart.recorder.blue

import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioTrack
import android.os.Handler
import android.os.Looper
import com.bluesmart.recorder.audio.BluetoothMicRoute
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.log.EventLog
import kotlin.math.PI
import kotlin.math.max
import kotlin.math.roundToInt
import kotlin.math.sin

/**
 * One beep pattern, shaped like a `BEEP_DEFAULTS` entry of the voice server
 * (bluedirector/voice/tts.py): [count] sine pulses of [ms] milliseconds at
 * [freq] Hz, separated by [gapMs] of silence, at peak amplitude [vol] (0..1).
 * A plain data shape so a future "take beep" preference can override any
 * field per event without touching playback.
 */
data class BeepSpec(
    val freq: Double,
    val ms: Int,
    val count: Int = 1,
    val gapMs: Int = 0,
    val vol: Double = 0.25,
)

/**
 * Synthesizes and plays the take beeps, mirroring the voice server's
 * `build_beep_buffer`: 44.1 kHz mono PCM, `count` sine pulses with a 5 ms
 * fade in/out per pulse. The spec table keeps the same event names as
 * `BEEP_DEFAULTS` so a `blue take beep` setting can later merge overrides
 * per event and per field, like `resolve_beep_specs` does server-side.
 */
object BeepSynth {

    const val SAMPLE_RATE = 44_100

    /** Per-pulse fade in/out, like the voice server's fixed 5 ms ramp. */
    const val FADE_MS = 5

    /** Take-beep events, named like the voice server's `BEEP_DEFAULTS`. */
    const val START = "start"
    const val STOP = "stop"

    /**
     * Spec per event — the same values the voice server plays for its start
     * and stop beeps, so a take on the phone sounds like one on Blue Client.
     */
    val SPECS: Map<String, BeepSpec> = mapOf(
        START to BeepSpec(freq = 880.0, ms = 90),
        STOP to BeepSpec(freq = 660.0, ms = 90),
    )

    /** Tracks still playing; freed by their end marker or by [release]. */
    private val live = mutableSetOf<AudioTrack>()

    /** The spec for [event]; unknown names fall back to [START], like the server. */
    fun spec(event: String): BeepSpec = SPECS[event] ?: SPECS.getValue(START)

    /** Renders [event]'s spec and plays it. */
    fun play(event: String) = play(spec(event))

    /**
     * How long [spec] sounds once played: the pulses plus the gaps between
     * them. Callers that must not race the beep (e.g. the call-link
     * release behind the stop beep) wait this long plus a margin.
     */
    fun durationMs(spec: BeepSpec): Long =
        spec.ms.toLong() * spec.count + spec.gapMs.toLong() * (spec.count - 1)

    /**
     * Renders [spec] and plays it. Media stream unless the Bluetooth call
     * link is fully OPEN: while it is still opening the call audio path
     * is not real yet and a 90 ms beep can be dropped whole, and while it
     * is closed the media stream keeps a headset mic from recording the
     * beep; the voice-call usage once the link is OPEN, because then only
     * call audio reaches the headset — the same switch [ReplySpeaker]
     * makes for TTS. The take beeps never overlap a recording (start
     * plays before AudioRecord opens, stop after it closes), so the call
     * route cannot feed back into a take. Quiet no-op when audio output
     * is unavailable.
     */
    fun play(spec: BeepSpec) {
        val pcm = render(spec)
        val usage = if (CallLink.state == BluetoothMicRoute.State.OPEN) {
            AudioAttributes.USAGE_VOICE_COMMUNICATION
        } else {
            AudioAttributes.USAGE_MEDIA
        }
        val track = try {
            AudioTrack.Builder()
                .setAudioAttributes(
                    AudioAttributes.Builder()
                        .setUsage(usage)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build()
                )
                .setAudioFormat(
                    AudioFormat.Builder()
                        .setSampleRate(SAMPLE_RATE)
                        .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                        .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                        .build()
                )
                .setBufferSizeInBytes(pcm.size * 2)
                .setTransferMode(AudioTrack.MODE_STATIC)
                .build()
        } catch (e: Exception) {
            report("take beep unavailable: ${e.message}")
            return
        }
        try {
            // Static playback: the end marker frees the track once the beep is over.
            track.setNotificationMarkerPosition(pcm.size)
            track.setPlaybackPositionUpdateListener(object : AudioTrack.OnPlaybackPositionUpdateListener {
                override fun onMarkerReached(t: AudioTrack) = discard(t)
                override fun onPeriodicNotification(t: AudioTrack) {}
            }, Handler(Looper.getMainLooper()))
            track.write(pcm, 0, pcm.size)
            synchronized(live) { live += track }
            track.play()
        } catch (e: Exception) {
            report("take beep failed: ${e.message}")
            discard(track)
        }
    }

    /** Releases any track still playing (service teardown). */
    fun release() {
        val tracks = synchronized(live) { live.toList().also { live.clear() } }
        for (track in tracks) {
            try { track.release() } catch (_: Exception) {}
        }
    }

    /**
     * `count` sine pulses of `ms` separated by `gapMs` of silence, rendered
     * into a single 16-bit PCM buffer — one write() feeds a static track.
     */
    fun render(spec: BeepSpec, sampleRate: Int = SAMPLE_RATE): ShortArray {
        val nPulse = max(1, sampleRate * spec.ms / 1000)
        val nGap = max(0, sampleRate * spec.gapMs / 1000)
        val ramp = FADE_MS * sampleRate / 1000
        val fades = ramp > 1 && ramp * 2 < nPulse
        val pulse = ShortArray(nPulse)
        for (i in 0 until nPulse) {
            var sample = spec.vol * sin(2.0 * PI * spec.freq * i / sampleRate)
            if (fades) {
                // The server's np.linspace(0→1 / 1→0, ramp) weights.
                if (i < ramp) sample *= i.toDouble() / (ramp - 1)
                else if (i >= nPulse - ramp) sample *= (nPulse - 1 - i).toDouble() / (ramp - 1)
            }
            pulse[i] = (sample * Short.MAX_VALUE).roundToInt()
                .coerceIn(Short.MIN_VALUE.toInt(), Short.MAX_VALUE.toInt()).toShort()
        }
        val out = ShortArray(nPulse * spec.count + nGap * (spec.count - 1))
        var at = 0
        repeat(spec.count) {
            if (it > 0) at += nGap // the buffer is already silence
            pulse.copyInto(out, at)
            at += nPulse
        }
        return out
    }

    private fun discard(track: AudioTrack) {
        synchronized(live) { live -= track }
        try { track.release() } catch (_: Exception) {}
    }

    /** EventLog needs android.util.Log, which unit tests only stub. */
    private fun report(message: String) {
        try {
            EventLog.error(tag = EventLog.AUDIO, message = message)
        } catch (_: RuntimeException) {}
    }
}
