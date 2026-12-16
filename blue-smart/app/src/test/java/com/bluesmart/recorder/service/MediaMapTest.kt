package com.bluesmart.recorder.service

import com.bluesmart.recorder.R
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/**
 * The slot→action resolution behind the media-key remap: the stored enum
 * name rules, a missing or unknown value falls back to the slot's
 * default, and `none` is a real action — the key is ignored, the card
 * button hidden.
 */
class MediaMapTest {

    @Test
    fun defaultsPreserveThePreviousHardcodedBehavior() {
        assertEquals(MediaAction.TOGGLE_RECORDING, MediaSlot.PLAY_PAUSE.default)
        assertEquals(MediaAction.REPLAY_LAST_RESPONSE, MediaSlot.PREVIOUS.default)
        assertEquals(MediaAction.CANCEL_OR_QUEUE, MediaSlot.NEXT.default)
        assertEquals(MediaAction.TOGGLE_RECORDING, MediaSlot.LOCKSCREEN_LEFT.default)
        assertEquals(MediaAction.DISMISS_MEDIA_BUTTONS, MediaSlot.LOCKSCREEN_RIGHT.default)
    }

    @Test
    fun nothingStoredFallsBackToTheDefault() {
        MediaSlot.entries.forEach { slot ->
            assertEquals(slot.default, MediaSlot.resolve(slot, null))
        }
    }

    @Test
    fun storedNamesResolveToTheirAction() {
        assertEquals(MediaAction.ENQUEUE_TAKE, MediaSlot.resolve(MediaSlot.NEXT, "ENQUEUE_TAKE"))
        assertEquals(MediaAction.STOP_SPEAKING, MediaSlot.resolve(MediaSlot.PREVIOUS, "STOP_SPEAKING"))
        assertEquals(MediaAction.STOP_SERVICE, MediaSlot.resolve(MediaSlot.PLAY_PAUSE, "STOP_SERVICE"))
        MediaAction.entries.forEach { action ->
            assertEquals(action, MediaSlot.resolve(MediaSlot.LOCKSCREEN_LEFT, action.name))
        }
    }

    @Test
    fun unknownStoredValuesFallBackToTheDefault() {
        // A mapping written by a newer build must not break an older one.
        assertEquals(MediaAction.CANCEL_OR_QUEUE, MediaSlot.resolve(MediaSlot.NEXT, "FUTURE_ACTION"))
        assertEquals(MediaAction.TOGGLE_RECORDING, MediaSlot.resolve(MediaSlot.PLAY_PAUSE, "toggle_recording"))
        assertEquals(MediaAction.DISMISS_MEDIA_BUTTONS, MediaSlot.resolve(MediaSlot.LOCKSCREEN_RIGHT, "garbage"))
        assertEquals(MediaAction.TOGGLE_RECORDING, MediaSlot.resolve(MediaSlot.PLAY_PAUSE, ""))
    }

    @Test
    fun noneIsStoredAndHonored() {
        assertEquals(MediaAction.NONE, MediaSlot.resolve(MediaSlot.LOCKSCREEN_LEFT, "NONE"))
        assertEquals(MediaAction.NONE, MediaSlot.resolve(MediaSlot.NEXT, "NONE"))
    }

    @Test
    fun noneRendersNoCardButton() {
        val idle = RecorderState(running = true, mode = ServiceMode.BLUE)
        assertNull(MediaAction.NONE.icon(idle))
        assertEquals("", MediaAction.NONE.displayName(idle))
        assertNull(MediaAction.NONE.hintLabel(idle))
    }

    @Test
    fun cardSlotIconsFollowTheState() {
        val idle = RecorderState(running = true, mode = ServiceMode.BLUE)
        val recording = idle.copy(phase = Phase.RECORDING)
        assertEquals(R.drawable.ic_record, MediaAction.TOGGLE_RECORDING.icon(idle))
        assertEquals(R.drawable.ic_stop, MediaAction.TOGGLE_RECORDING.icon(recording))
        assertEquals(R.drawable.ic_queue, MediaAction.CANCEL_OR_QUEUE.icon(idle.copy(turnRunning = true)))
        assertEquals(R.drawable.ic_mic, MediaAction.CANCEL_OR_QUEUE.icon(idle.copy(speaking = true)))
        assertEquals(R.drawable.ic_close, MediaAction.CANCEL_OR_QUEUE.icon(recording))
    }

    @Test
    fun muteShowsTheStateNotTheTapsAction() {
        // Unmuted: a plain speaker — the app can be heard. Muted: a
        // slashed speaker — every sound is off.
        val idle = RecorderState(running = true, mode = ServiceMode.BLUE)
        val muted = idle.copy(muted = true)
        assertEquals(R.drawable.ic_volume, MediaAction.MUTE.icon(idle))
        assertEquals(R.drawable.ic_volume_off, MediaAction.MUTE.icon(muted))
        assertEquals("Mute", MediaAction.MUTE.displayName(idle))
        assertEquals("Unmute", MediaAction.MUTE.displayName(muted))
        assertEquals("mute", MediaAction.MUTE.hintLabel(idle))
        assertEquals("unmute", MediaAction.MUTE.hintLabel(muted))
    }

    @Test
    fun everySlotAcceptsTheMuteAction() {
        MediaSlot.entries.forEach { slot ->
            assertEquals(MediaAction.MUTE, MediaSlot.resolve(slot, "MUTE"))
        }
    }

    @Test
    fun cardButtonNamesFollowTheState() {
        val blue = RecorderState(running = true, mode = ServiceMode.BLUE)
        assertEquals("Record", MediaAction.TOGGLE_RECORDING.displayName(blue))
        assertEquals("Stop & send", MediaAction.TOGGLE_RECORDING.displayName(blue.copy(phase = Phase.RECORDING)))
        assertEquals("Stop & save", MediaAction.TOGGLE_RECORDING.displayName(
            blue.copy(mode = ServiceMode.RECORDER, phase = Phase.RECORDING)
        ))
        assertEquals("Cancel take", MediaAction.CANCEL_OR_QUEUE.displayName(blue.copy(phase = Phase.RECORDING)))
        assertEquals("Queue a take", MediaAction.CANCEL_OR_QUEUE.displayName(blue.copy(turnRunning = true)))
        assertEquals(
            "Record, reply resumes",
            MediaAction.CANCEL_OR_QUEUE.displayName(blue.copy(speaking = true)),
        )
    }
}
