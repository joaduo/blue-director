package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ReplySpeakerTest {

    private val text = "First sentence here. Second one follows. And a third to close."

    @Test fun resumeFromZeroRepeatsAll() {
        assertEquals(text, ReplySpeaker.resumeFrom(text, 0))
    }

    @Test fun resumeRestartsTheCutSentence() {
        val cut = text.indexOf("follows")
        assertEquals("Second one follows. And a third to close.", ReplySpeaker.resumeFrom(text, cut))
    }

    @Test fun resumeAtASentenceStartKeepsIt() {
        val cut = text.indexOf("And a third")
        assertEquals("And a third to close.", ReplySpeaker.resumeFrom(text, cut))
    }

    @Test fun resumePastTheEndIsEmpty() {
        assertEquals("", ReplySpeaker.resumeFrom(text, text.length))
    }

    // ---- resolveTurnFinal: the hands-free arming rule at turn_end ----

    private fun auto(turnId: String, id: Long) =
        ReplyItem("read me", false, id, origin = ReplyOrigin.AUTO, turnId = turnId)

    @Test
    fun turnEndFlagsTheLastQueuedAutoRead() {
        val first = auto("t1", 1)
        val last = auto("t1", 2)
        val mark = resolveTurnFinal("t1", listOf(first, last), current = null, lastRead = null, lastEnqueued = last)
        assertEquals(TurnFinalMark.PENDING, mark)
        assertTrue(last.turnFinal)
        assertFalse(first.turnFinal) // intermediate replies never arm
    }

    @Test
    fun turnEndFlagsTheReadInFlight() {
        val last = auto("t1", 2)
        val mark = resolveTurnFinal("t1", emptyList(), current = last, lastRead = null, lastEnqueued = last)
        assertEquals(TurnFinalMark.PENDING, mark)
        assertTrue(last.turnFinal)
    }

    @Test
    fun turnEndIgnoresOtherTurnsAndManualReads() {
        val other = auto("t2", 3)
        val manual = ReplyItem("bubble tap", false, 4, origin = ReplyOrigin.MANUAL, turnId = "t1")
        val mark = resolveTurnFinal("t1", listOf(other, manual), current = null, lastRead = null, lastEnqueued = null)
        assertEquals(TurnFinalMark.NONE, mark)
        assertFalse(other.turnFinal)
        assertFalse(manual.turnFinal)
    }

    @Test
    fun turnEndAfterTheReadFinishedOwesTheReopen() {
        val last = auto("t1", 2)
        last.turnFinal = false
        val mark = resolveTurnFinal("t1", emptyList(), current = null, lastRead = last, lastEnqueued = last)
        assertEquals(TurnFinalMark.READ, mark)
    }

    @Test
    fun turnEndAfterACutReadOwesNothing() {
        val last = auto("t1", 2)
        val older = auto("t1", 1) // an intermediate read that did complete
        val mark = resolveTurnFinal("t1", emptyList(), current = null, lastRead = older, lastEnqueued = last)
        assertEquals(TurnFinalMark.NONE, mark)
        assertFalse(last.turnFinal)
    }

    @Test
    fun turnEndWithNothingEnqueuedOwesNothing() {
        val mark = resolveTurnFinal("t1", emptyList(), current = null, lastRead = null, lastEnqueued = null)
        assertEquals(TurnFinalMark.NONE, mark)
    }
}
