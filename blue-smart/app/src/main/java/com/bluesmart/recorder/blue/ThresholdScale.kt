package com.bluesmart.recorder.blue

import kotlin.math.exp
import kotlin.math.ln
import kotlin.math.roundToInt

/**
 * The voice-threshold slider's non-linear scale: exponential across
 * [BluePrefs.SILENCE_THRESHOLD_RANGE] — `MIN * (MAX/MIN)^pos` — so the
 * low end where sensitive mics tune (≈5–30) takes most of the track
 * while the top stays reachable: pos .5 → ~22, pos .69 → 40. The mic
 * meters share [posOf] so their cut marker stays aligned with the knob.
 */
object ThresholdScale {
    private val range = BluePrefs.SILENCE_THRESHOLD_RANGE
    private val min = range.first.toDouble()
    private val max = range.last.toDouble()
    private val logRatio = ln(max / min)

    /** Threshold (RMS×1000) at slider [pos] in 0..1. */
    fun thresholdAt(pos: Float): Int =
        (min * exp(logRatio * pos.toDouble().coerceIn(0.0, 1.0)))
            .roundToInt()
            .coerceIn(range)

    /** Slider position in 0..1 of threshold [level] (RMS×1000) — [thresholdAt]'s inverse. */
    fun posOf(level: Float): Float =
        (ln(level.toDouble().coerceIn(min, max) / min) / logRatio)
            .toFloat()
            .coerceIn(0f, 1f)
}
