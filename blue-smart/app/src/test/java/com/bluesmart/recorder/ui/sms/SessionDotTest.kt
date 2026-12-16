package com.bluesmart.recorder.ui.sms

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The session dot's "believed live" — a sent outbound inside the idle
 * window, newer than the last `ses=off` marker.
 */
class SessionDotTest {

    private val now = 10_000_000L

    @Test
    fun neverSentIsNotLive() {
        assertFalse(sessionLive(lastSentAt = null, sessionEndedAt = 0, now = now))
    }

    @Test
    fun recentSentIsLive() {
        assertTrue(sessionLive(lastSentAt = now - 1_000, sessionEndedAt = 0, now = now))
    }

    @Test
    fun expiredSentIsNotLive() {
        // The idle window mirrors the server's session_idle_s default.
        assertFalse(
            sessionLive(lastSentAt = now - SESSION_IDLE_MS - 1, sessionEndedAt = 0, now = now)
        )
    }

    @Test
    fun sentRightAtTheWindowEdgeIsStillLive() {
        assertTrue(
            sessionLive(lastSentAt = now - SESSION_IDLE_MS, sessionEndedAt = 0, now = now)
        )
    }

    @Test
    fun endedAfterTheLastSendIsNotLive() {
        // `ses=off` marked at its own send's timestamp — that send never
        // counts as activity after the marker.
        val endedAt = now - 1_000
        assertFalse(sessionLive(lastSentAt = endedAt, sessionEndedAt = endedAt, now = now))
    }

    @Test
    fun aSendAfterTheEndIsLiveAgain() {
        val endedAt = now - 5_000
        assertTrue(sessionLive(lastSentAt = endedAt + 1, sessionEndedAt = endedAt, now = now))
    }
}
