package com.bluesmart.recorder.blue

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The reply-gating rules ([ReplyPolicy]): who owns a reply, the mutes and
 * the source gate, the catch-up staleness window, and when a send lands
 * behind a running turn or waiting prompts.
 */
class ReplyPolicyTest {

    private val clientId = "phone-1"
    private val ours = ReplySync.Assignment(target = clientId, source = "mic", sourceKind = "user")
    private val theirs = ReplySync.Assignment(target = "other", source = "mic", sourceKind = "user")

    // ---- replyOurs ----

    @Test
    fun catchUpCountsOnlyOurOwnPendingTurn() {
        assertTrue(ReplyPolicy.replyOurs(live = false, assignment = null, ownLatest = true, owns = true, clientId))
        assertFalse(ReplyPolicy.replyOurs(live = false, assignment = ours, ownLatest = false, owns = true, clientId))
    }

    @Test
    fun liveWithoutAnAssignmentFallsBackToOurOwnTurn() {
        assertTrue(ReplyPolicy.replyOurs(live = true, assignment = null, ownLatest = true, owns = true, clientId))
        assertFalse(ReplyPolicy.replyOurs(live = true, assignment = null, ownLatest = false, owns = false, clientId))
    }

    @Test
    fun aLiveAssignmentMustTargetThisPhone() {
        assertTrue(ReplyPolicy.replyOurs(live = true, assignment = ours, ownLatest = false, owns = false, clientId))
        assertFalse(ReplyPolicy.replyOurs(live = true, assignment = theirs, ownLatest = true, owns = true, clientId))
    }

    @Test
    fun ourOwnTurnSpeaksOnlyWhileLatest() {
        // A newer own turn running means the older one's replies are no longer ours.
        assertTrue(ReplyPolicy.replyOurs(live = true, assignment = ours, ownLatest = true, owns = true, clientId))
        assertFalse(ReplyPolicy.replyOurs(live = true, assignment = ours, ownLatest = false, owns = true, clientId))
    }

    // ---- replyAllowed ----

    @Test
    fun notOursNeverSpeaks() {
        assertFalse(ReplyPolicy.replyAllowed(ours = false, muted = false, appMuted = false, automated = false, speakAutomated = true, speakReplies = true))
    }

    @Test
    fun eitherMuteSilences() {
        assertFalse(ReplyPolicy.replyAllowed(ours = true, muted = true, appMuted = false, automated = false, speakAutomated = true, speakReplies = true))
        assertFalse(ReplyPolicy.replyAllowed(ours = true, muted = false, appMuted = true, automated = false, speakAutomated = true, speakReplies = true))
    }

    @Test
    fun theSourceGatePicksItsOwnPref() {
        assertTrue(ReplyPolicy.replyAllowed(ours = true, muted = false, appMuted = false, automated = false, speakAutomated = false, speakReplies = true))
        assertFalse(ReplyPolicy.replyAllowed(ours = true, muted = false, appMuted = false, automated = true, speakAutomated = false, speakReplies = true))
        assertTrue(ReplyPolicy.replyAllowed(ours = true, muted = false, appMuted = false, automated = true, speakAutomated = true, speakReplies = false))
    }

    // ---- catchUpStale ----

    @Test
    fun liveRepliesAreNeverStale() {
        assertFalse(ReplyPolicy.catchUpStale(live = true, ageMs = Long.MAX_VALUE, catchUpMinutes = 5))
    }

    @Test
    fun catchUpPastTheWindowIsStale() {
        val window = 5 * 60_000L
        assertFalse(ReplyPolicy.catchUpStale(live = false, ageMs = window, catchUpMinutes = 5))
        assertTrue(ReplyPolicy.catchUpStale(live = false, ageMs = window + 1, catchUpMinutes = 5))
    }

    // ---- queuedBehind ----

    @Test
    fun emptyTrackerAndQueueQueueNothing() {
        assertFalse(ReplyPolicy.queuedBehind(TurnTracker(clientId), PromptQueue(), "conv-a"))
    }

    @Test
    fun aRunningTurnInTheRefQueuesTheSend() {
        val tracker = TurnTracker(clientId)
        tracker.register("t1", now = 0, ref = "conv-a")
        assertTrue(ReplyPolicy.queuedBehind(tracker, PromptQueue(), "conv-a"))
        assertFalse(ReplyPolicy.queuedBehind(tracker, PromptQueue(), "conv-b"))
    }

    @Test
    fun aWaitingPromptInTheRefQueuesTheSend() {
        val queue = PromptQueue()
        queue.add(QueuedPrompt("p1", "conv-a", "text", "mic", "user", position = 1, at = 0))
        assertTrue(ReplyPolicy.queuedBehind(TurnTracker(clientId), queue, "conv-a"))
        assertFalse(ReplyPolicy.queuedBehind(TurnTracker(clientId), queue, "conv-b"))
    }
}
