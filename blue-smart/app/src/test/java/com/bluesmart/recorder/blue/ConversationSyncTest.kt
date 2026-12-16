package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ConversationSyncTest {

    private val sync = ConversationSync()

    @Test fun helloAckAdoptsTheConversation() {
        assertTrue(sync.apply("2026-11-17#001", "Planning", 1, force = true))
        assertEquals("2026-11-17#001", sync.ref)
        assertEquals("Planning", sync.title)
        assertEquals(1, sync.version)
        assertFalse(sync.stale)
    }

    @Test fun conversationChangedSwitchesRef() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertTrue(sync.apply("2026-11-17#002", "two", 2))
        assertEquals("2026-11-17#002", sync.ref)
        assertEquals("two", sync.title)
        assertEquals(2, sync.version)
    }

    @Test fun sameRefUpdatesTitleAndVersion() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertFalse(sync.apply("2026-11-17#001", "renamed", 2))
        assertEquals("renamed", sync.title)
        assertEquals(2, sync.version)
    }

    @Test fun retitleAppliesOnlyToTheShownConversation() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertTrue(sync.retitle("2026-11-17#001", "renamed"))
        assertEquals("renamed", sync.title)
        assertFalse(sync.retitle("2026-11-17#001", "renamed"))
        // A rename elsewhere: ignored, and not a missed switch.
        assertFalse(sync.retitle("2026-11-17#002", "other"))
        assertEquals("renamed", sync.title)
        assertFalse(sync.stale)
        assertFalse(sync.retitle("2026-11-17#001", null))
    }

    @Test fun foreignStoredEventMarksStale() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertTrue(sync.owns("2026-11-17#001"))
        assertFalse(sync.owns("2026-11-17#002"))
        assertTrue(sync.stale)
    }

    @Test fun mismatchedRefThenSessionApplyConverges() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertFalse(sync.owns("2026-11-17#002"))
        assertTrue(sync.apply("2026-11-17#002", "two", 2))
        assertFalse(sync.stale)
        assertEquals("2026-11-17#002", sync.ref)
    }

    @Test fun eventsWithoutARefAreAlwaysOurs() {
        assertTrue(sync.owns(null))
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertTrue(sync.owns(null))
        assertFalse(sync.stale)
    }

    @Test fun backgroundTurnIsRecognizedUntilItsEnd() {
        sync.apply("2026-11-17#002", "two", 2, force = true)
        // Assign of a turn left running in #001, at the version we follow.
        assertTrue(sync.background("speech_assign", "t1", "2026-11-17#001", 2))
        assertTrue(sync.background("agent_message", "t1", "2026-11-17#001", -1))
        assertTrue(sync.background("turn_end", "t1", "2026-11-17#001", -1))
        // Forgotten after its turn_end.
        assertFalse(sync.background("agent_message", "t1", "2026-11-17#001", -1))
        assertFalse(sync.stale)
    }

    @Test fun newerVersionAssignIsAMissedSwitchNotBackground() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertFalse(sync.background("speech_assign", "t1", "2026-11-17#002", 2))
        assertFalse(sync.owns("2026-11-17#002"))
        assertTrue(sync.stale)
    }

    @Test fun unknownTurnOnForeignRefIsNotBackground() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertFalse(sync.background("user_message", "tx", "2026-11-17#002", -1))
        assertFalse(sync.background("speech_assign", "t1", "2026-11-17#001", 1))
    }

    @Test fun noSnapshotYetAcceptsAnything() {
        assertTrue(sync.owns("2026-11-17#007"))
        assertFalse(sync.stale)
    }

    @Test fun olderVersionNamingAnotherRefIsAStaleSnapshot() {
        sync.apply("2026-11-17#002", "two", 5, force = true)
        assertFalse(sync.apply("2026-11-17#001", "one", 3))
        assertTrue(sync.stale)
        assertEquals("2026-11-17#002", sync.ref)
    }

    @Test fun helloAckAlwaysAppliesEvenABackwardsVersion() {
        sync.apply("2026-11-17#002", "two", 5, force = true)
        // Server restarted: the epoch reset while the ref moved on.
        assertTrue(sync.apply("2026-11-17#003", "three", 1, force = true))
        assertEquals("2026-11-17#003", sync.ref)
        assertEquals(1, sync.version)
    }

    @Test fun resetDropsTheIdentity() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.owns("2026-11-17#002")
        sync.reset()
        assertNull(sync.ref)
        assertNull(sync.title)
        assertEquals(-1, sync.version)
        assertFalse(sync.stale)
    }

    // ---- Coupled / decoupled focus ----

    @Test fun pinningShowsThePinnedConversationAndKeepsTheServerOne() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertFalse(sync.decoupled)
        assertTrue(sync.pin("2026-11-17#002", "two"))
        assertTrue(sync.decoupled)
        assertEquals("2026-11-17#002", sync.ref)
        assertEquals("two", sync.title)
        assertEquals("2026-11-17#001", sync.serverRef)
    }

    @Test fun pinningTheShownConversationDoesNotMoveTheStage() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertFalse(sync.pin("2026-11-17#001"))
        assertTrue(sync.decoupled)
        assertEquals("one", sync.title) // inherited from the server identity
    }

    @Test fun decoupledServerSwitchDoesNotMoveTheStage() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#001")
        // conversation_changed, a session fetch, and a reconnect's hello_ack.
        assertFalse(sync.apply("2026-11-17#002", "two", 2))
        assertFalse(sync.apply("2026-11-17#003", "three", 1, force = true))
        assertEquals("2026-11-17#001", sync.ref)
        assertEquals("one", sync.title)
        assertEquals("2026-11-17#003", sync.serverRef)
        assertEquals(1, sync.version)
        assertFalse(sync.stale)
    }

    @Test fun decoupledForeignRefsAreNeverStale() {
        sync.apply("2026-11-17#002", "two", 5, force = true)
        sync.pin("2026-11-17#001")
        assertFalse(sync.owns("2026-11-17#002"))
        assertTrue(sync.owns("2026-11-17#001"))
        // A stale (older) snapshot naming another ref: no revalidation either.
        assertFalse(sync.apply("2026-11-17#003", "three", 3))
        assertFalse(sync.stale)
        assertEquals("2026-11-17#002", sync.serverRef)
    }

    @Test fun decoupledForeignAssignIsBackgroundWhateverItsVersion() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#001")
        // The server-current moved on to #002 (newer epoch): coupled, that
        // assign would be a missed switch — pinned, it is background traffic.
        assertTrue(sync.background("speech_assign", "t1", "2026-11-17#002", 2))
        assertTrue(sync.background("agent_message", "t1", "2026-11-17#002", -1))
        assertFalse(sync.background("speech_assign", "t2", "2026-11-17#001", 2))
        assertFalse(sync.stale)
    }

    @Test fun unpinFollowsTheServerAgain() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        assertTrue(sync.unpin())
        assertFalse(sync.decoupled)
        assertEquals("2026-11-17#001", sync.ref)
        assertEquals("one", sync.title)
        // Coupled again: a foreign ref is a missed switch once more.
        assertFalse(sync.owns("2026-11-17#003"))
        assertTrue(sync.stale)
    }

    @Test fun unpinOnTheServerConversationDoesNotMoveTheStage() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#001")
        assertFalse(sync.unpin())
    }

    @Test fun restoredPinShowsBeforeAnySnapshot() {
        // Start: the persisted pin comes back before the bus connects.
        assertTrue(sync.pin("2026-11-17#004"))
        assertEquals("2026-11-17#004", sync.ref)
        assertNull(sync.title)
        assertFalse(sync.apply("2026-11-17#001", "one", 1, force = true))
        assertEquals("2026-11-17#004", sync.ref)
        // The identity fetch fills the title in.
        assertTrue(sync.retitle("2026-11-17#004", "four"))
        assertEquals("four", sync.title)
    }

    @Test fun retitleTracksBothConversations() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        // A rename of the (hidden) server-current one: not shown, but kept.
        assertFalse(sync.retitle("2026-11-17#001", "uno"))
        assertTrue(sync.retitle("2026-11-17#002", "dos"))
        assertEquals("dos", sync.title)
        sync.unpin()
        assertEquals("uno", sync.title)
    }

    @Test fun deletedFocusFallsBackToAPinOnTheServerConversation() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        // conversation_deleted {ref:#002}: re-pin to the server-current one —
        // still decoupled, the stage moves.
        val fallback = sync.serverRef!!
        assertTrue(sync.pin(fallback))
        assertTrue(sync.decoupled)
        assertEquals("2026-11-17#001", sync.ref)
        assertEquals("one", sync.title)
    }

    @Test fun resetDropsThePinToo() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002")
        sync.reset()
        assertFalse(sync.decoupled)
        assertNull(sync.ref)
        assertNull(sync.serverRef)
    }

    // ---- Tool-driven switch (from_ref) + leader rule on couple (§11) ----

    @Test fun decoupledOnTheToolConversationFollowsTheSwitch() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        // A tool in #002 (our pin) created/resumed #003: follow.
        assertTrue(sync.follows("2026-11-17#002", "2026-11-17#003"))
        // Elsewhere, or with no from_ref (a UI/REST switch): stay pinned.
        assertFalse(sync.follows("2026-11-17#001", "2026-11-17#003"))
        assertFalse(sync.follows(null, "2026-11-17#003"))
        // Already there (the second of created/changed): nothing to do.
        assertTrue(sync.pin("2026-11-17#003"))
        assertFalse(sync.follows("2026-11-17#002", "2026-11-17#003"))
    }

    @Test fun coupledNeverFollowsThroughFromRef() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        assertFalse(sync.follows("2026-11-17#001", "2026-11-17#002"))
        // The global switch moves it as always.
        assertTrue(sync.apply("2026-11-17#002", null, 2))
    }

    @Test fun focusDirectiveMovesThePinWhileDecoupled() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        // Our own tool's isolated create/resume: re-pin to its ref.
        assertEquals("2026-11-17#003", sync.directiveTarget("2026-11-17#003"))
        assertNull(sync.directiveTarget(null))
        // Already there: nothing to do.
        sync.pin("2026-11-17#003")
        assertNull(sync.directiveTarget("2026-11-17#003"))
        assertEquals("2026-11-17#003", sync.ref)
        assertTrue(sync.decoupled)
    }

    @Test fun focusDirectiveIsIgnoredWhileCoupled() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        // Re-coupled between the tool call and the directive: the
        // phone follows the global conversation now — no re-pin.
        assertNull(sync.directiveTarget("2026-11-17#002"))
        assertFalse(sync.decoupled)
        assertEquals("2026-11-17#001", sync.ref)
    }

    @Test fun coupleKeepsTheStageUntilTheServerAnswers() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        assertEquals("2026-11-17#002", sync.couple())
        assertFalse(sync.decoupled)
        assertEquals("2026-11-17#002", sync.ref)
        assertEquals("two", sync.title)
    }

    @Test fun coupleAsLeaderDoesNotMoveTheStage() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        sync.couple()
        // No other coupled follower: the server resumes #002 — no jump.
        assertFalse(sync.apply("2026-11-17#002", "two", 2))
        assertEquals("2026-11-17#002", sync.ref)
        assertEquals("2026-11-17#002", sync.serverRef)
        // …and the session check confirming it changes nothing either.
        assertFalse(sync.apply("2026-11-17#002", "two", 2))
    }

    @Test fun coupleAsFollowerJumpsToTheGlobalConversation() {
        sync.apply("2026-11-17#001", "one", 1, force = true)
        sync.pin("2026-11-17#002", "two")
        sync.couple()
        // Another coupled follower exists: GET /agent/session keeps #001.
        assertTrue(sync.apply("2026-11-17#001", "one", 1))
        assertEquals("2026-11-17#001", sync.ref)
        assertEquals("one", sync.title)
    }

    @Test fun focusMessageCarriesCurrentOnlyOnCouple() {
        val couple = SecretaryBus.focusMessage(null, "2026-11-17#002")
        assertTrue(couple.isNull("conversation"))
        assertEquals("2026-11-17#002", couple.getString("current"))
        assertFalse(SecretaryBus.focusMessage("2026-11-17#002", "x").has("current"))
        assertFalse(SecretaryBus.focusMessage(null).has("current"))
    }
}
