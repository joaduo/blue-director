package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs

class BeepSynthTest {

    private val sr = BeepSynth.SAMPLE_RATE

    /** Positive-going zero crossings → the rendered dominant frequency. */
    private fun measuredFreq(pcm: ShortArray, sampleRate: Int): Double {
        var crossings = 0
        for (i in 1 until pcm.size) {
            if (pcm[i - 1] <= 0 && pcm[i] > 0) crossings++
        }
        return crossings * sampleRate.toDouble() / pcm.size
    }

    @Test fun onePulseMatchesTheSpecDuration() {
        val pcm = BeepSynth.render(BeepSpec(freq = 880.0, ms = 90), sr)
        assertEquals(sr * 90 / 1000, pcm.size)
    }

    @Test fun durationMsCountsPulsesAndGaps() {
        assertEquals(90L, BeepSynth.durationMs(BeepSpec(freq = 880.0, ms = 90)))
        assertEquals(140L, BeepSynth.durationMs(BeepSpec(freq = 880.0, ms = 70, count = 2)))
        assertEquals(230L, BeepSynth.durationMs(BeepSpec(freq = 880.0, ms = 70, count = 2, gapMs = 90)))
    }

    @Test fun countAndGapExtendTheBuffer() {
        val spec = BeepSpec(freq = 880.0, ms = 70, count = 2, gapMs = 90)
        val pcm = BeepSynth.render(spec, sr)
        val nPulse = sr * 70 / 1000
        val nGap = sr * 90 / 1000
        assertEquals(2 * nPulse + nGap, pcm.size)
        for (i in nPulse until nPulse + nGap) { // the gap is digital silence
            assertEquals(0, pcm[i].toInt())
        }
    }

    @Test fun fadesBoundTheEdgesOfEachPulse() {
        val pcm = BeepSynth.render(BeepSpec(freq = 880.0, ms = 90, vol = 1.0), sr)
        assertEquals(0, pcm[0].toInt())
        assertEquals(0, pcm[pcm.size - 1].toInt())
        val ramp = BeepSynth.FADE_MS * sr / 1000
        // amplitude ramps up through the fade-in, down through the fade-out
        assertTrue(abs(pcm[ramp].toInt()) > abs(pcm[1].toInt()))
        assertTrue(abs(pcm[pcm.size - ramp - 1].toInt()) > abs(pcm[pcm.size - 2].toInt()))
    }

    @Test fun peakMatchesTheSpecVolume() {
        val pcm = BeepSynth.render(BeepSpec(freq = 880.0, ms = 90, vol = 0.25), sr)
        val peak = pcm.maxOf { abs(it.toInt()) }
        // the sine's crest can fall between samples
        assertEquals(0.25 * Short.MAX_VALUE, peak.toDouble(), 0.03 * Short.MAX_VALUE)
    }

    @Test fun startAndStopMatchTheVoiceServerSpecs() {
        val start = BeepSynth.spec(BeepSynth.START)
        val stop = BeepSynth.spec(BeepSynth.STOP)
        assertNotEquals(start.freq, stop.freq)
        assertEquals(880.0, start.freq, 0.0)
        assertEquals(660.0, stop.freq, 0.0)
        assertEquals(90, start.ms)
        assertEquals(90, stop.ms)
        assertEquals(0.25, start.vol, 0.0)
        assertEquals(0.25, stop.vol, 0.0)
        assertEquals(
            start.freq, measuredFreq(BeepSynth.render(start, sr), sr), 15.0,
        )
        assertEquals(
            stop.freq, measuredFreq(BeepSynth.render(stop, sr), sr), 15.0,
        )
    }

    @Test fun anUnknownEventFallsBackToStart() {
        assertEquals(BeepSynth.spec(BeepSynth.START), BeepSynth.spec("bogus"))
    }
}
