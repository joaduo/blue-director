package com.bluesmart.recorder.ui.sms

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * The take-end resolution — "no text prompt" mode and the mid-take
 * dictate & send all reduce to [resolveTakeEnd]. Hands-free is not an
 * input: a visible composer means review-then-send however the take was
 * started (mic button, media key, loop rearm); only a hidden composer
 * ships a finished take.
 */
class TakeEndTest {

    @Test
    fun visibleComposerInsertsAtTheCursor() {
        assertEquals(TakeEnd.INSERT, resolveTakeEnd(sendOnTakeEnd = false, composerVisible = true))
    }

    @Test
    fun hiddenComposerSendsTheTakeOnFinish() {
        // "No text prompt" mode: the take is untracked and its text ships.
        assertEquals(TakeEnd.SEND_TAKE, resolveTakeEnd(sendOnTakeEnd = false, composerVisible = false))
    }

    @Test
    fun queuedSendMergesAndShipsTheDraftOnce() {
        // Dictate & send: the final text lands, the whole draft ships.
        assertEquals(TakeEnd.SEND_DRAFT, resolveTakeEnd(sendOnTakeEnd = true, composerVisible = true))
    }

    @Test
    fun queuedSendWithoutTheFieldSendsOnlyTheTake() {
        assertEquals(TakeEnd.SEND_TAKE, resolveTakeEnd(sendOnTakeEnd = true, composerVisible = false))
    }
}
