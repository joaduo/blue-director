package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class ThresholdScaleTest {

    @Test
    fun trackEndsHitTheRangeEnds() {
        assertEquals(BluePrefs.SILENCE_THRESHOLD_RANGE.first, ThresholdScale.thresholdAt(0f))
        assertEquals(BluePrefs.SILENCE_THRESHOLD_RANGE.last, ThresholdScale.thresholdAt(1f))
        assertEquals(0f, ThresholdScale.posOf(BluePrefs.SILENCE_THRESHOLD_RANGE.first.toFloat()), 0.0001f)
        assertEquals(1f, ThresholdScale.posOf(BluePrefs.SILENCE_THRESHOLD_RANGE.last.toFloat()), 0.0001f)
    }

    @Test
    fun lowEndGetsTheFineTravel() {
        // Half the track reaches only ~22 of 5..100…
        assertTrue(ThresholdScale.thresholdAt(0.5f) in 20..25)
        // …and 40 — the old slider's top — lands near 0.69.
        assertEquals(0.69f, ThresholdScale.posOf(40f), 0.01f)
    }

    @Test
    fun roundTripReturnsTheThreshold() {
        BluePrefs.SILENCE_THRESHOLD_RANGE.forEach { threshold ->
            assertEquals(threshold, ThresholdScale.thresholdAt(ThresholdScale.posOf(threshold.toFloat())))
        }
    }

    @Test
    fun outOfTrackValuesClamp() {
        assertEquals(BluePrefs.SILENCE_THRESHOLD_RANGE.first, ThresholdScale.thresholdAt(-1f))
        assertEquals(BluePrefs.SILENCE_THRESHOLD_RANGE.last, ThresholdScale.thresholdAt(2f))
        assertEquals(0f, ThresholdScale.posOf(0f))
        assertEquals(1f, ThresholdScale.posOf(1_000f))
    }
}
