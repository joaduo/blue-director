package com.bluesmart.recorder.audio

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class SpeechActivityTest {

    private fun frames(activity: SpeechActivity, rms: Float, count: Int) =
        repeat(count) { activity.onFrame(rms) }

    @Test
    fun `below the slider is silence, above is voice`() {
        val activity = SpeechActivity(minRms = 0.02f)
        assertFalse(activity.onFrame(0.01f))
        assertTrue(activity.onFrame(0.05f))
    }

    @Test
    fun `hysteresis rides out the band between exit and enter`() {
        val activity = SpeechActivity(minRms = 0.02f)
        assertTrue(activity.onFrame(0.05f)) // voice opens
        // Exit is enter*0.5 = 0.01: frames in the band still count as voice.
        assertTrue(activity.onFrame(0.015f))
        assertTrue(activity.onFrame(0.011f))
        assertFalse(activity.onFrame(0.005f)) // below exit — the run closes
    }

    @Test
    fun `sustained loudness raises the cut on its own`() {
        val activity = SpeechActivity(minRms = 0.02f)
        // A constant 0.015 room: silent under the slider, but it slowly
        // teaches the floor until the effective threshold adapts to it.
        frames(activity, 0.015f, 400) // ~16 s at the 40 ms cadence
        assertTrue(activity.enterRms > 0.02f)
        assertFalse(activity.onFrame(0.015f))
    }

    @Test
    fun `noise above the slider stops voicing once the floor catches up`() {
        val activity = SpeechActivity(minRms = 0.02f)
        assertTrue(activity.onFrame(0.03f)) // at first, 0.03 reads as voice
        frames(activity, 0.03f, 200) // ~8 s — the floor converges to 0.03
        assertEquals(0.08f, activity.enterRms, 0.001f) // capped at minRms*4
        assertFalse(activity.onFrame(0.03f)) // exit 0.04 > 0.03 — the run closes
    }

    @Test
    fun `noise past twice the slider still voices — the server decides`() {
        val activity = SpeechActivity(minRms = 0.02f)
        // The cap keeps signals ≥ 2× the slider voiced forever: energy alone
        // cannot tell loud speech from loud noise, so it is sent and the
        // server's VAD filters it. Quieter noise adapts away instead.
        frames(activity, 0.05f, 400)
        assertTrue(activity.onFrame(0.05f))
    }

    @Test
    fun `speech with ambient gaps keeps the cut at the slider`() {
        val activity = SpeechActivity(minRms = 0.02f)
        // Bursts at 0.1 with gaps at a 0.005 room — the floor snaps back at
        // every gap and never climbs toward the speech level.
        repeat(50) {
            frames(activity, 0.1f, 10)
            frames(activity, 0.005f, 10)
        }
        assertTrue(activity.floor < 0.007f) // the ambient, not the speech
        assertEquals(0.02f, activity.enterRms, 0.001f) // still the slider
        assertTrue(activity.onFrame(0.1f))
    }

    @Test
    fun `the cut is capped at four times the slider`() {
        val activity = SpeechActivity(minRms = 0.005f)
        frames(activity, 0.05f, 400) // a genuinely hot input
        assertEquals(0.02f, activity.enterRms, 0.001f) // 0.005 * 4, not 0.05 * 3
    }

    @Test
    fun `a zero threshold voices every frame — the server decides`() {
        val activity = SpeechActivity(minRms = 0f)
        assertTrue(activity.onFrame(0f))
        assertTrue(activity.onFrame(0.0001f))
        assertTrue(activity.onFrame(0.5f))
    }

    @Test
    fun `the slider retunes a live take`() {
        val activity = SpeechActivity(minRms = 0.02f)
        activity.minRms = 0.05f // the hands-free slider moved mid-take
        assertEquals(0.05f, activity.enterRms, 0.0001f)
        assertFalse(activity.onFrame(0.03f))
    }
}
