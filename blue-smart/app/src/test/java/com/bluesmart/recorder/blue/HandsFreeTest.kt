package com.bluesmart.recorder.blue

import com.bluesmart.recorder.blue.HandsFree.Event
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class HandsFreeTest {

    private fun vad(silenceMs: Long = 1_200, start: Long = 0) =
        HandsFree.Vad(silenceMs, start)

    @Test
    fun `stop words match after normalization`() {
        assertTrue(HandsFree.isStopWord("stop"))
        assertTrue(HandsFree.isStopWord("Stop!"))
        assertTrue(HandsFree.isStopWord("  parar.  "))
        assertTrue(HandsFree.isStopWord("PARAR"))
        assertFalse(HandsFree.isStopWord("stop it")) // normalized "stopit" — not a command
        assertFalse(HandsFree.isStopWord("para"))
        assertFalse(HandsFree.isStopWord("unstoppable"))
        assertFalse(HandsFree.isStopWord(""))
    }

    @Test
    fun `silence after voice ends the take`() {
        val vad = vad(silenceMs = 1_200)
        vad.onFrame(true, 100)
        assertNull(vad.onFrame(false, 200))
        assertNull(vad.onFrame(false, 1_300)) // 1 100 ms < 1 200 ms
        assertEquals(Event.END_OF_SPEECH, vad.onFrame(false, 1_400))
    }

    @Test
    fun `no voice within the window discards the take`() {
        val vad = vad(silenceMs = 1_200)
        assertNull(vad.onFrame(false, 1_199))
        assertEquals(Event.NO_SPEECH, vad.onFrame(false, 1_200))
    }

    @Test
    fun `voice resets the silence clock`() {
        val vad = vad(silenceMs = 1_200)
        vad.onFrame(true, 100)
        vad.onFrame(false, 200)
        vad.onFrame(false, 1_300)
        vad.onFrame(true, 1_400) // speech resumes — silence clock restarts
        assertNull(vad.onFrame(false, 1_500))
        assertEquals(Event.END_OF_SPEECH, vad.onFrame(false, 2_800))
    }

    @Test
    fun `voice just inside the window turns the cut into a send`() {
        val vad = vad(silenceMs = 1_200)
        vad.onFrame(true, 1_100) // voice at 1.1 s of the 1.2 s window
        vad.onFrame(false, 1_200)
        assertNull(vad.onFrame(false, 2_300)) // the window restarts after voice
        assertEquals(Event.END_OF_SPEECH, vad.onFrame(false, 2_400))
    }

    @Test
    fun `the decision fires once`() {
        val vad = vad(silenceMs = 1_200)
        assertEquals(Event.NO_SPEECH, vad.onFrame(false, 2_000))
        assertTrue(vad.fired)
        assertNull(vad.onFrame(false, 20_000))
        assertNull(vad.onFrame(true, 21_000))
    }

    @Test
    fun `the silence run tracks the streak heading for the cut`() {
        val vad = vad(silenceMs = 1_200)
        vad.onFrame(true, 100)
        assertEquals(0L, vad.silenceRunMs)
        vad.onFrame(false, 200)
        assertEquals(0L, vad.silenceRunMs) // run starts on the first quiet frame
        vad.onFrame(false, 700)
        assertEquals(500L, vad.silenceRunMs)
        vad.onFrame(true, 800)
        assertEquals(0L, vad.silenceRunMs) // voice clears it
    }

    @Test
    fun `pre-voice quiet grows toward the same cut`() {
        val vad = vad(silenceMs = 1_200)
        assertFalse(vad.voiced)
        vad.onFrame(false, 1_000)
        assertEquals(1_000L, vad.quietMs)
        assertEquals(1_200L, vad.quietLimitMs)
    }

    @Test
    fun `voice restarts the quiet run toward the same window`() {
        val vad = vad(silenceMs = 1_200)
        vad.onFrame(false, 1_000)
        vad.onFrame(true, 1_100)
        assertTrue(vad.voiced)
        assertEquals(0L, vad.quietMs)
        assertEquals(1_200L, vad.quietLimitMs)
        vad.onFrame(false, 1_500)
        assertEquals(0L, vad.quietMs) // the run starts on the first quiet frame
        vad.onFrame(false, 2_200)
        assertEquals(700L, vad.quietMs)
    }
}
