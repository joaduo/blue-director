package com.bluesmart.recorder.ui.sms

import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * The take-end resolution — "no text prompt" mode, hands-free and the
 * mid-take dictate & send all reduce to [resolveTakeEnd].
 */
class TakeEndTest {

    @Test
    fun visibleComposerInsertsAtTheCursor() {
        assertEquals(TakeEnd.INSERT, resolveTakeEnd(handsFree = false, sendOnTakeEnd = false, composerVisible = true))
    }

    @Test
    fun hiddenComposerSendsTheTakeOnFinish() {
        // "No text prompt" mode: the take is untracked and its text ships.
        assertEquals(TakeEnd.SEND_TAKE, resolveTakeEnd(handsFree = false, sendOnTakeEnd = false, composerVisible = false))
    }

    @Test
    fun queuedSendMergesAndShipsTheDraftOnce() {
        // Dictate & send: the final text lands, the whole draft ships.
        assertEquals(TakeEnd.SEND_DRAFT, resolveTakeEnd(handsFree = false, sendOnTakeEnd = true, composerVisible = true))
    }

    @Test
    fun queuedSendWithoutTheFieldSendsOnlyTheTake() {
        assertEquals(TakeEnd.SEND_TAKE, resolveTakeEnd(handsFree = false, sendOnTakeEnd = true, composerVisible = false))
    }

    @Test
    fun handsFreeSendsRegardlessOfTheField() {
        assertEquals(TakeEnd.SEND_TAKE, resolveTakeEnd(handsFree = true, sendOnTakeEnd = false, composerVisible = true))
        assertEquals(TakeEnd.SEND_TAKE, resolveTakeEnd(handsFree = true, sendOnTakeEnd = false, composerVisible = false))
    }

    @Test
    fun handsFreeWithAQueuedSendStillMergesTheDraft() {
        assertEquals(TakeEnd.SEND_DRAFT, resolveTakeEnd(handsFree = true, sendOnTakeEnd = true, composerVisible = true))
    }
}
