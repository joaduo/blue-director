package com.bluesmart.recorder.service

import com.bluesmart.recorder.blue.BusState
import com.bluesmart.recorder.blue.ChatMessage
import com.bluesmart.recorder.blue.ChatRole
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ControlPanelTest {
    private val connected = RecorderState(running = true, mode = ServiceMode.BLUE, bus = BusState.CONNECTED)

    @Test fun visibleOnlyWithMediaButtonsOffAndConnected() {
        assertTrue(ControlPanel.visible(connected, mediaButtonsArmed = false))
        assertFalse(ControlPanel.visible(connected, mediaButtonsArmed = true))
        assertFalse(ControlPanel.visible(connected.copy(bus = BusState.CONNECTING), mediaButtonsArmed = false))
        assertFalse(ControlPanel.visible(connected.copy(bus = BusState.OFFLINE), mediaButtonsArmed = false))
        assertFalse(ControlPanel.visible(connected.copy(mode = ServiceMode.RECORDER), mediaButtonsArmed = false))
        assertFalse(ControlPanel.visible(connected.copy(running = false), mediaButtonsArmed = false))
    }

    @Test fun recordInterruptsOnlyAnIdleBusyTurn() {
        assertFalse(ControlPanel.recordInterrupts(connected))
        assertTrue(ControlPanel.recordInterrupts(connected.copy(turnRunning = true)))
        assertTrue(ControlPanel.recordInterrupts(connected.copy(speaking = true)))
        assertFalse(ControlPanel.recordInterrupts(connected.copy(speaking = true, phase = Phase.RECORDING)))
    }

    @Test fun slotIsCancelDuringATakeAndQueueDuringAReply() {
        assertEquals(ControlPanel.Slot.NONE, ControlPanel.slot(connected))
        assertEquals(ControlPanel.Slot.QUEUE, ControlPanel.slot(connected.copy(turnRunning = true)))
        // A turn running while its reply is read is still a running turn —
        // the take queues behind it.
        assertEquals(
            ControlPanel.Slot.QUEUE,
            ControlPanel.slot(connected.copy(turnRunning = true, speaking = true)),
        )
        // Pure speech — a reply read after its turn, a replayed message —
        // offers the take that pauses it and resumes it after.
        assertEquals(ControlPanel.Slot.RECORD_RESUME, ControlPanel.slot(connected.copy(speaking = true)))
        assertEquals(ControlPanel.Slot.CANCEL, ControlPanel.slot(connected.copy(phase = Phase.RECORDING)))
        assertEquals(ControlPanel.Slot.CANCEL, ControlPanel.slot(connected.copy(phase = Phase.CONNECTING, turnRunning = true)))
    }

    @Test fun recordFaceFollowsWhatATapDoes() {
        assertEquals(ControlPanel.RecordFace.RECORD, ControlPanel.recordFace(connected))
        assertEquals(ControlPanel.RecordFace.CONNECTING, ControlPanel.recordFace(connected.copy(phase = Phase.CONNECTING)))
        assertEquals(ControlPanel.RecordFace.SEND, ControlPanel.recordFace(connected.copy(phase = Phase.RECORDING, speaking = true)))
        assertEquals(ControlPanel.RecordFace.INTERRUPT_TURN, ControlPanel.recordFace(connected.copy(turnRunning = true)))
        assertEquals(
            ControlPanel.RecordFace.INTERRUPT_SPEECH,
            ControlPanel.recordFace(connected.copy(turnRunning = true, speaking = true)),
        )
    }

    @Test fun repeatTargetsTheNewestCompleteAgentReply() {
        fun msg(id: Long, role: ChatRole, text: String = "hi", final: Boolean = true) =
            ChatMessage(id = id, role = role, text = text, at = id, final = final)
        assertNull(ControlPanel.repeatTarget(emptyList()))
        assertNull(ControlPanel.repeatTarget(listOf(msg(1, ChatRole.USER))))
        val messages = listOf(
            msg(1, ChatRole.AGENT),
            msg(2, ChatRole.AGENT, text = " "),
            msg(3, ChatRole.USER),
            msg(4, ChatRole.NOTICE),
            msg(5, ChatRole.AGENT, final = false),
        )
        assertEquals(1L, ControlPanel.repeatTarget(messages)?.id)
        val quiet = ChatMessage(id = 6, role = ChatRole.AGENT, text = "note", at = 6, quiet = true)
        assertEquals(1L, ControlPanel.repeatTarget(messages + quiet)?.id)
    }
}
