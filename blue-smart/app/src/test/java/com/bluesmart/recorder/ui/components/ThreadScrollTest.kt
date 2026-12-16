package com.bluesmart.recorder.ui.components

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The follow-newest rule both chat threads share: new arrivals scroll only
 * while the last visible row sits within three of the end; nothing laid
 * out yet counts as bottom.
 */
class ChatAtBottomTest {

    @Test
    fun nothingLaidOutIsBottom() {
        assertTrue(chatAtBottom(lastVisibleIndex = null, itemCount = 10))
    }

    @Test
    fun lastRowVisibleIsBottom() {
        assertTrue(chatAtBottom(lastVisibleIndex = 9, itemCount = 10))
    }

    @Test
    fun withinEdgeIsStillBottom() {
        // Two rows above the end still follow.
        assertTrue(chatAtBottom(lastVisibleIndex = 7, itemCount = 10))
    }

    @Test
    fun scrolledPastEdgeIsNotBottom() {
        assertFalse(chatAtBottom(lastVisibleIndex = 6, itemCount = 10))
        assertFalse(chatAtBottom(lastVisibleIndex = 0, itemCount = 10))
    }

    @Test
    fun shortListAlwaysFollows() {
        // Lists shorter than the edge can never scroll away.
        assertTrue(chatAtBottom(lastVisibleIndex = 0, itemCount = 2))
    }

    @Test
    fun emptyListIsBottom() {
        assertTrue(chatAtBottom(lastVisibleIndex = null, itemCount = 0))
    }
}
