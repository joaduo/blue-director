package com.bluesmart.recorder.blue

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class TurnTrackerTest {

    private val tracker = TurnTracker("blue-smart-me")

    private fun ev(type: String, turnId: String, vararg extra: Pair<String, Any>): BusEvent {
        val json = JSONObject().put("type", type).put("turn_id", turnId)
        extra.forEach { (k, v) -> json.put(k, v) }
        return BusEvent(json)
    }

    @Test fun ignoresTurnsItDidNotStart() {
        assertNull(tracker.onEvent(ev("agent_message", "other", "text" to "hi"), 0))
        assertFalse(tracker.owns("other"))
    }

    @Test fun followsAnOwnTurnToDone() {
        tracker.register("t1", 0)
        assertEquals(TurnUpdate.Heard("t1"), tracker.onEvent(ev("user_message", "t1"), 10))
        assertEquals(TurnState.HEARD, tracker.get("t1")!!.state)
        assertEquals(TurnUpdate.Reply("t1", vetoed = false), tracker.onEvent(ev("agent_message", "t1"), 20))
        assertEquals(TurnState.ANSWERING, tracker.get("t1")!!.state)
        assertEquals(TurnUpdate.Done("t1"), tracker.onEvent(ev("turn_end", "t1", "interrupted" to false), 30))
        assertTrue(tracker.running().isEmpty())
    }

    /** A live message boundary counts as a reply: it is spoken and marks the turn answered. */
    @Test fun aMessageBoundaryCountsAsAReply() {
        tracker.register("t1", 0)
        assertEquals(
            TurnUpdate.Reply("t1", vetoed = false),
            tracker.onEvent(ev("message_end", "t1", "n" to 0, "text" to "hi"), 1),
        )
        assertEquals(TurnState.ANSWERING, tracker.get("t1")!!.state)
        // the turn stays open — more messages may follow
        assertEquals(TurnUpdate.Reply("t1", vetoed = false), tracker.onEvent(ev("message_end", "t1", "n" to 1), 2))
    }

    @Test fun speechAssignedToAnotherClientIsAVeto() {
        tracker.register("t1", 0)
        tracker.onEvent(ev("speech_assign", "t1", "target" to "webclient-ab"), 1)
        assertEquals(TurnUpdate.Reply("t1", vetoed = true), tracker.onEvent(ev("agent_message", "t1"), 2))
    }

    @Test fun speechAssignedToNoneIsAVetoAndToUsIsNot() {
        tracker.register("t1", 0)
        tracker.onEvent(ev("speech_assign", "t1", "target" to "none"), 1) // e.g. server muted
        assertEquals(TurnUpdate.Reply("t1", vetoed = true), tracker.onEvent(ev("agent_message", "t1"), 2))
        tracker.register("t2", 0)
        tracker.onEvent(ev("speech_assign", "t2", "target" to "blue-smart-me"), 1)
        assertEquals(TurnUpdate.Reply("t2", vetoed = false), tracker.onEvent(ev("agent_message", "t2"), 2))
    }

    @Test fun errorAndInterruptFailTheTurn() {
        tracker.register("t1", 0)
        val failed = tracker.onEvent(ev("turn_end", "t1", "interrupted" to false, "error" to "boom"), 1)
        assertEquals(TurnUpdate.Failed("t1", interrupted = false, error = "boom"), failed)
        tracker.register("t2", 0)
        val stopped = tracker.onEvent(ev("turn_end", "t2", "interrupted" to true), 1)
        assertEquals(TurnUpdate.Failed("t2", interrupted = true, error = null), stopped)
        assertEquals(TurnState.FAILED, tracker.get("t2")!!.state)
    }

    @Test fun droppedTakeIsReported() {
        tracker.register("t1", 0)
        val update = tracker.onEvent(ev("notice", "t1", "reason" to "no_transcript"), 1)
        assertEquals(TurnUpdate.Dropped("t1", "no_transcript"), update)
        assertFalse(tracker.get("t1")!!.state.running)
    }

    /**
     * No time-based expiry: a slow agent and a transport failure look alike
     * to a timer, so a turn stays pending past the old 90 s threshold until
     * an event or the server's open_turns snapshot resolves it.
     */
    @Test fun aTurnWithoutEventsStaysPending() {
        tracker.register("t1", 0)
        tracker.onEvent(ev("user_message", "t1"), 10)
        assertEquals(TurnState.HEARD, tracker.get("t1")!!.state)
        assertEquals(listOf("t1"), tracker.running().map { it.turnId })
    }

    @Test fun aLateReplyStillArrives() {
        tracker.register("t1", 0)
        assertEquals(TurnUpdate.Reply("t1", vetoed = false), tracker.onEvent(ev("agent_message", "t1"), 300_000))
        assertEquals(TurnState.ANSWERING, tracker.get("t1")!!.state)
    }

    /** The server may have lost the turn, yet its reply is still worth hearing. */
    @Test fun aReplyToATurnTheServerClosedStillArrives() {
        tracker.register("t1", 0)
        tracker.closeNotIn(emptySet())
        assertEquals(TurnState.LOST, tracker.get("t1")!!.state)
        assertEquals(TurnUpdate.Reply("t1", vetoed = false), tracker.onEvent(ev("agent_message", "t1"), 100_000))
    }

    @Test fun aNoticeWithoutReasonIsNotADrop() {
        tracker.register("t1", 0)
        assertNull(tracker.onEvent(ev("notice", "t1"), 1))
        assertEquals(TurnState.SENT, tracker.get("t1")!!.state)
    }

    @Test fun turnsTheServerNoLongerHasOpenAreLost() {
        tracker.register("gone", 100)
        tracker.register("open", 200)
        tracker.register("done", 300)
        tracker.onEvent(ev("turn_end", "done"), 301)
        val lost = tracker.closeNotIn(setOf("open"))
        assertEquals(listOf("gone"), lost.map { it.turnId })
        assertEquals(TurnState.LOST, tracker.get("gone")!!.state)
        assertTrue(tracker.get("open")!!.state.running)
        assertEquals(TurnState.DONE, tracker.get("done")!!.state)
    }

    /** A prompt waiting in the server's queue is not running — the mic loop stays open. */
    @Test fun aQueuedTurnWaitsWithoutRunning() {
        tracker.register("t1", 0, ref = "conv-a")
        assertEquals(TurnUpdate.Queued("t1"), tracker.onEvent(ev("turn_queued", "t1", "ref" to "conv-a"), 1))
        assertEquals(TurnState.QUEUED, tracker.get("t1")!!.state)
        assertTrue(tracker.running().isEmpty())
        assertTrue(tracker.runningIn("conv-a").isEmpty())
        // its turn starts — heard and running again
        assertEquals(TurnUpdate.Heard("t1"), tracker.onEvent(ev("user_message", "t1"), 2))
        assertEquals(TurnState.HEARD, tracker.get("t1")!!.state)
        assertEquals(listOf("t1"), tracker.runningIn("conv-a").map { it.turnId })
    }

    /** The promotion can surface as a speech_assign before the stored user_message. */
    @Test fun aQueuedTurnPromotedBySpeechAssignRunsAgain() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.onEvent(ev("turn_queued", "t1"), 1)
        tracker.onEvent(ev("speech_assign", "t1", "target" to "blue-smart-me"), 2)
        assertEquals(TurnState.SENT, tracker.get("t1")!!.state)
        assertEquals(listOf("t1"), tracker.running().map { it.turnId })
    }

    @Test fun anUnqueuedPromptIsDropped() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.onEvent(ev("turn_queued", "t1"), 1)
        assertEquals(TurnUpdate.Dropped("t1", "unqueued"), tracker.onEvent(ev("turn_unqueued", "t1"), 2))
        assertEquals(TurnState.DROPPED, tracker.get("t1")!!.state)
        assertTrue(tracker.running().isEmpty())
    }

    /** A turn in conversation B must not gate conversation A's mic; an unpinned turn gates both. */
    @Test fun runningGatesOnlyTheConversationTheTurnRunsIn() {
        tracker.register("in-a", 0, ref = "conv-a")
        tracker.register("in-b", 0, ref = "conv-b")
        tracker.register("unpinned", 0)
        assertEquals(setOf("in-a", "unpinned"), tracker.runningIn("conv-a").map { it.turnId }.toSet())
        assertEquals(setOf("in-b", "unpinned"), tracker.runningIn("conv-b").map { it.turnId }.toSet())
        // nothing followed yet: conservatively busy everywhere
        assertEquals(3, tracker.runningIn(null).size)
        tracker.onEvent(ev("turn_end", "in-a"), 1)
        assertEquals(listOf("unpinned"), tracker.runningIn("conv-a").map { it.turnId })
    }

    /** The pin says where the prompt waits; the server's answer is the truth when it differs. */
    @Test fun theServerTruthWinsOverThePin() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.repin("t1", "conv-b")
        assertEquals("conv-b", tracker.get("t1")!!.ref)
        assertTrue(tracker.runningIn("conv-a").isEmpty())
        assertEquals(listOf("t1"), tracker.runningIn("conv-b").map { it.turnId })
    }

    @Test fun queuedTurnsResolveAgainstTheSnapshot() {
        tracker.register("waiting", 0, ref = "conv-a")
        tracker.register("promoted", 0, ref = "conv-a")
        tracker.register("gone", 0, ref = "conv-a")
        listOf("waiting", "promoted", "gone").forEach { tracker.onEvent(ev("turn_queued", it), 1) }
        val lost = tracker.closeNotIn(open = setOf("promoted"), queued = setOf("waiting"))
        assertEquals(listOf("gone"), lost.map { it.turnId })
        assertEquals(TurnState.QUEUED, tracker.get("waiting")!!.state)
        assertEquals(TurnState.HEARD, tracker.get("promoted")!!.state)
        assertEquals(TurnState.LOST, tracker.get("gone")!!.state)
    }

    /**
     * Queueing is not an interruption: a prompt waiting in the
     * conversation's queue never becomes `latest`, so the running
     * turn's replies keep passing BlueReplies' own-latest speech gate
     * (`own && tracker.latest?.turnId == turnId`) while the waiter
     * sits. Once the queued prompt's own turn starts, it takes over.
     */
    @Test fun aQueuedTurnNeverCountsAsLatest() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.onEvent(ev("user_message", "t1"), 1)
        tracker.onEvent(ev("agent_message", "t1"), 2)
        tracker.register("t2", 3, ref = "conv-a", state = TurnState.QUEUED)
        tracker.onEvent(ev("turn_queued", "t2", "ref" to "conv-a"), 4)
        // t1 is still answering — its replies are held/spoken, not dropped
        assertTrue(tracker.owns("t1") && tracker.latest?.turnId == "t1")
        assertTrue(tracker.owns("t2") && tracker.latest?.turnId != "t2")
        tracker.onEvent(ev("turn_end", "t1"), 5)
        tracker.onEvent(ev("speech_assign", "t2", "target" to "blue-smart-me"), 6)
        assertEquals("t2", tracker.latest?.turnId)
    }

    /** A `user_message` promotion counts too — the waiter is latest only once it actually runs. */
    @Test fun aQueuedTurnCountsOnceItsTurnStarts() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.register("t2", 1, ref = "conv-a", state = TurnState.QUEUED)
        assertEquals("t1", tracker.latest?.turnId)
        tracker.onEvent(ev("user_message", "t2"), 2)
        assertEquals("t2", tracker.latest?.turnId)
    }

    /**
     * Registered optimistically QUEUED while a turn runs (`submitPrompt`,
     * `onUpload`), a send that the server ran anyway reconciles back to
     * `latest` with its first event.
     */
    @Test fun anOptimisticallyQueuedSendReconcilesWhenItRuns() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.register("t2", 1, ref = "conv-a", state = TurnState.QUEUED)
        assertEquals("t1", tracker.latest?.turnId)
        assertEquals(listOf("t1"), tracker.running().map { it.turnId })
        tracker.onEvent(ev("speech_assign", "t2", "target" to "blue-smart-me"), 2)
        assertEquals(TurnState.SENT, tracker.get("t2")!!.state)
        assertEquals("t2", tracker.latest?.turnId)
    }

    /**
     * The surviving turn of a merge is `latest` only once it leaves the
     * queue — the folded prompt's `turn_end {merged}` alone does not
     * crown it while the running turn still answers.
     */
    @Test fun aMergedBatchTurnCountsOnceItLeavesTheQueue() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.register("t2", 1, ref = "conv-a")
        tracker.register("t3", 2, ref = "conv-a")
        tracker.onEvent(ev("turn_queued", "t2"), 3)
        tracker.onEvent(ev("turn_queued", "t3"), 4)
        tracker.onEvent(ev("turn_end", "t3", "merged" to true, "merged_into" to "t2"), 5)
        assertEquals(TurnState.DONE, tracker.get("t3")!!.state)
        assertEquals("t1", tracker.latest?.turnId) // t2 still waits
        tracker.onEvent(ev("speech_assign", "t2", "target" to "blue-smart-me"), 6)
        assertEquals("t2", tracker.latest?.turnId)
    }

    /**
     * A queued prompt folded into a batch turn (`turn_end {merged,
     * merged_into}`) resolves done — and the surviving turn answers
     * its text, so it is followed as the latest own turn.
     */
    @Test fun aMergedPromptFollowsTheSurvivingTurn() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.register("t2", 1, ref = "conv-a")
        tracker.onEvent(ev("turn_queued", "t2"), 2)
        val update = tracker.onEvent(
            ev("turn_end", "t2", "merged" to true, "merged_into" to "t1"), 3,
        )
        assertEquals(TurnUpdate.Done("t2"), update)
        assertEquals(TurnState.DONE, tracker.get("t2")!!.state)
        assertEquals("t1", tracker.latest?.turnId)
        assertEquals(listOf("t1"), tracker.runningIn("conv-a").map { it.turnId })
    }

    /** A prompt folded into another client's turn adopts it — its events now drive it like an own turn. */
    @Test fun aMergeIntoAForeignTurnAdoptsIt() {
        tracker.register("t2", 0, ref = "conv-a")
        tracker.onEvent(ev("turn_queued", "t2"), 1)
        tracker.onEvent(ev("turn_end", "t2", "merged" to true, "merged_into" to "w1"), 2)
        assertTrue(tracker.owns("w1"))
        assertEquals(TurnState.SENT, tracker.get("w1")!!.state)
        assertEquals("conv-a", tracker.get("w1")!!.ref)
        assertEquals(TurnUpdate.Heard("w1"), tracker.onEvent(ev("user_message", "w1"), 3))
    }

    /**
     * Regression for the wedged queue: a dropped prompt's closing
     * `turn_end {unqueued, interrupted}` must never leave the turn
     * "running" — that flag gates the hands-free mic.
     */
    @Test fun anUnqueuedTurnsEndCanNotLatchRunning() {
        tracker.register("t1", 0, ref = "conv-a")
        tracker.onEvent(ev("turn_queued", "t1"), 1)
        tracker.onEvent(ev("turn_unqueued", "t1"), 2)
        tracker.onEvent(ev("turn_end", "t1", "interrupted" to true, "unqueued" to true), 3)
        assertFalse(tracker.get("t1")!!.state.running)
        assertTrue(tracker.running().isEmpty())
        assertTrue(tracker.runningIn("conv-a").isEmpty())
    }

    @Test fun keepsAtMostTwentyTurnsDroppingFinishedFirst() {
        tracker.register("running", 0)
        repeat(TurnTracker.MAX_TURNS) { i ->
            tracker.register("t$i", i + 1L)
            tracker.onEvent(ev("turn_end", "t$i"), i + 2L)
        }
        assertEquals(TurnTracker.MAX_TURNS, tracker.all.size)
        assertTrue(tracker.owns("running"))
        assertFalse(tracker.owns("t0"))
    }
}
