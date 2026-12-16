package com.bluesmart.recorder.audio

import kotlin.math.sqrt

/**
 * Gate on the PCM stream before it reaches the take sink (blue mode):
 * slices the capture into fixed frames, measures each frame's RMS (0-1),
 * decides voice with [activity] (adaptive floor + hysteresis), flags
 * whether voice ever crossed the threshold, reports every frame to
 * [onFrame] (the hands-free VAD's and the level meter's input) and,
 * optionally, trims silences — a pause longer than [maxPauseMs] collapses
 * to a [padMs] breath instead of shipping dead air to Whisper. Mirrors
 * the web client's SilenceTrimmer.
 */
class SpeechGate(
    private val sink: TakeSink,
    /** Minimum RMS voice threshold (0-1): the adaptive gate may raise it in a loud room. */
    voiceRms: Float,
    /** Silence runs longer than this (ms) collapse to [padMs]; null = keep everything. */
    private val maxPauseMs: Int?,
    private val frameMs: Int = FRAME_MS,
    private val padMs: Int = PAD_MS,
) : TakeSink {

    override val label: String get() = sink.label

    /** The frame decider — retuned live via [SpeechActivity.minRms]; the meter reads its thresholds. */
    val activity = SpeechActivity(voiceRms)

    /** Called once per frame with its RMS and the voice decision, on the capture thread. */
    var onFrame: (Float, Boolean) -> Unit = { _, _ -> }

    /** True once any frame counted as voice — pure-silence takes can be dropped before upload. */
    var voiced = false
        private set

    private var frameBytes = 0
    private var tail = ByteArray(0)
    private val pending = ArrayDeque<ByteArray>()
    private var pendingMs = 0

    override fun open(sampleRate: Int) {
        frameBytes = sampleRate * frameMs / 1000 * 2
        sink.open(sampleRate)
    }

    override fun write(pcm: ByteArray, length: Int) {
        var data = pcm
        var size = length
        if (tail.isNotEmpty()) { // finish the frame the last read cut short
            val need = frameBytes - tail.size
            if (size < need) {
                tail += pcm.copyOf(size)
                return
            }
            data = tail + pcm.copyOf(size)
            size += tail.size
            tail = ByteArray(0)
        }
        var offset = 0
        while (offset + frameBytes <= size) {
            process(data.copyOfRange(offset, offset + frameBytes))
            offset += frameBytes
        }
        if (offset < size) tail = data.copyOfRange(offset, size)
    }

    /** One frame: report it, then keep it (voice) or hold it (silence — kept or collapsed later). */
    private fun process(frame: ByteArray) {
        val rms = rmsOf(frame)
        val voice = activity.onFrame(rms)
        onFrame(rms, voice)
        if (voice) {
            voiced = true
            flushPending()
            sink.write(frame, frame.size)
        } else {
            pending.addLast(frame)
            pendingMs += frameMs
            // A flush never writes more than a trimmed pause back — frames
            // beyond it can never reach the sink, so a measuring gate (a
            // discard sink under it) does not pile them up either.
            if (maxPauseMs != null) {
                while (pendingMs > maxPauseMs + padMs) {
                    pending.removeFirst()
                    pendingMs -= frameMs
                }
            }
        }
    }

    /** A pause within budget survives whole; a longer one collapses to the pad closest to the speech. */
    private fun flushPending() {
        val keep = if (maxPauseMs != null && pendingMs > maxPauseMs) {
            pending.takeLast((padMs / frameMs).coerceAtLeast(1))
        } else {
            pending.toList()
        }
        pending.clear()
        pendingMs = 0
        for (frame in keep) sink.write(frame, frame.size)
    }

    override fun close(): Take? {
        if (tail.isNotEmpty()) process(tail)
        tail = ByteArray(0)
        flushPending()
        return sink.close()
    }

    private fun rmsOf(frame: ByteArray): Float {
        if (frame.size < 2) return 0f
        var sum = 0.0
        var i = 0
        while (i + 1 < frame.size) {
            val sample = (frame[i].toInt() and 0xFF) or (frame[i + 1].toInt() shl 8)
            sum += sample.toDouble() * sample
            i += 2
        }
        return (sqrt(sum / (frame.size / 2)) / 32768.0).toFloat()
    }

    companion object {
        const val FRAME_MS = 40
        const val PAD_MS = 200
    }
}
