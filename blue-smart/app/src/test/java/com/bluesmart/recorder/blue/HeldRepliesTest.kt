package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/**
 * The speak-last hold: the newest eligible reply of a turn replaces the
 * older one, `turn_end` releases it once, and the drop paths forget it
 * without speaking.
 */
class HeldRepliesTest {

    @Test
    fun theNewestHeldReplyWins() {
        val held = HeldReplies()
        held.hold("t1", "First message.", 1, "es")
        held.hold("t1", "Final message.", 2, "en")
        assertEquals(HeldReplies.Held("Final message.", 2, "en"), held.flush("t1"))
    }

    @Test
    fun aTurnEndingWithNothingHeldSpeaksNothing() {
        val held = HeldReplies()
        assertNull(held.flush("t1"))
        held.hold("t2", "Other turn.", 1)
        assertNull(held.flush("t1"))
    }

    @Test
    fun flushEmptiesTheTurn() {
        val held = HeldReplies()
        held.hold("t1", "Only once.", 1)
        held.flush("t1")
        assertNull(held.flush("t1")) // a second turn_end must not repeat it
    }

    @Test
    fun turnsHoldIndependently() {
        val held = HeldReplies()
        held.hold("t1", "Turn one.", 1)
        held.hold("t2", "Turn two.", 2)
        assertEquals(HeldReplies.Held("Turn two.", 2), held.flush("t2"))
        assertEquals(HeldReplies.Held("Turn one.", 1), held.flush("t1"))
    }

    @Test
    fun dropForgetsWithoutSpeaking() {
        val held = HeldReplies()
        held.hold("t1", "Unqueued.", 1)
        held.drop("t1")
        assertNull(held.flush("t1"))
        held.drop(null) // a foreign event names no turn — a no-op
    }

    @Test
    fun clearForgetsEveryTurn() {
        val held = HeldReplies()
        held.hold("t1", "Interrupted.", 1)
        held.hold("t2", "Also interrupted.", 2)
        held.clear()
        assertNull(held.flush("t1"))
        assertNull(held.flush("t2"))
    }
}
