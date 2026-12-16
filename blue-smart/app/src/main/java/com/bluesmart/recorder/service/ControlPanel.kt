package com.bluesmart.recorder.service

import com.bluesmart.recorder.blue.BusState
import com.bluesmart.recorder.blue.ChatMessage
import com.bluesmart.recorder.blue.ChatRole

/**
 * The notification control panel: while media buttons are off the
 * lockscreen loses the media session's player, so the foreground
 * notification turns into the Hands Free bottom bar (minus the gear).
 * Collapsed: status marquee, repeat, the cancel/queue/record-resume slot
 * and record/interrupt; expanded adds a second row with the media-keys
 * and hands-free toggles. Pure decisions live here; the service builds
 * the RemoteViews.
 */
object ControlPanel {

    /** The slot left of record — the bar's (and the web client's) secondary button. */
    enum class Slot {
        /** Nothing to cancel or queue: the slot stays empty so record never shifts. */
        NONE,
        /** A take is open: discard it. */
        CANCEL,
        /** A reply runs: the take sends at once — its prompt waits in the server's queue until the turn closes. */
        QUEUE,
        /**
         * Speech is playing with no turn running (a reply being read, a
         * replayed message): open a take — the speech pauses for it and
         * resumes from where it reached once the take ends.
         */
        RECORD_RESUME,
    }

    /** What the record button does right now — its icon follows it. */
    enum class RecordFace {
        /** Idle: open a take. */
        RECORD,
        /** Waiting for the Bluetooth mic: a tap cancels. */
        CONNECTING,
        /** A take records: a tap ends it and sends the audio. */
        SEND,
        /** The agent is answering: a tap interrupts the turn and opens a take. */
        INTERRUPT_TURN,
        /** Blue is reading aloud: a tap stops the speech and opens a take. */
        INTERRUPT_SPEECH,
    }

    /** Shown only with media buttons off and blue mode connected to the bus. */
    fun visible(state: RecorderState, mediaButtonsArmed: Boolean): Boolean =
        !mediaButtonsArmed && state.blue && state.bus == BusState.CONNECTED

    /** A reply streaming or being read — the record button's `busy`. */
    private fun busy(state: RecorderState) = state.turnRunning || state.speaking

    /**
     * The bottom bar's record button: while a reply streams or is read,
     * an idle tap interrupts it before the take opens.
     */
    fun recordInterrupts(state: RecorderState): Boolean =
        state.phase == Phase.IDLE && busy(state)

    /**
     * The slot's face: QUEUE only while a turn really runs — the only
     * case where the take's prompt waits in the server-side queue. Pure
     * speech offers the record-and-resume take instead.
     */
    fun slot(state: RecorderState): Slot = when {
        state.phase != Phase.IDLE -> Slot.CANCEL
        state.turnRunning -> Slot.QUEUE
        state.speaking -> Slot.RECORD_RESUME
        else -> Slot.NONE
    }

    fun recordFace(state: RecorderState): RecordFace = when {
        state.phase == Phase.CONNECTING -> RecordFace.CONNECTING
        state.phase == Phase.RECORDING -> RecordFace.SEND
        state.speaking -> RecordFace.INTERRUPT_SPEECH
        state.turnRunning -> RecordFace.INTERRUPT_TURN
        else -> RecordFace.RECORD
    }

    /**
     * What "repeat" reads — the bubble a tap in the chat would read: the
     * newest complete spoken-kind agent reply (quiet messages are text-only);
     * null when there is none.
     */
    fun repeatTarget(messages: List<ChatMessage>): ChatMessage? =
        messages.lastOrNull { it.role == ChatRole.AGENT && it.final && !it.quiet && it.text.isNotBlank() }
}
