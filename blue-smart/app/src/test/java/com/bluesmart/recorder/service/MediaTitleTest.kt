package com.bluesmart.recorder.service

import org.junit.Assert.assertEquals
import org.junit.Test

class MediaTitleTest {
    private val blue = RecorderState(running = true, mode = ServiceMode.BLUE)

    @Test fun recordingIsAPaddedSecondsCounter() {
        assertEquals("●  0", MediaTitle.recording(0, null))
        assertEquals("●  7", MediaTitle.recording(7, null))
        assertEquals("● 42", MediaTitle.recording(42, null))
        assertEquals("●165", MediaTitle.recording(165, null))
        assertEquals("● -15", MediaTitle.recording(165, 15))
        assertEquals("●  -5", MediaTitle.recording(175, 5))
        assertEquals("●   0", MediaTitle.recording(180, 0))
    }

    @Test fun noBluePrefix() {
        assertEquals("ready", MediaTitle.of(blue, 0))
        assertEquals("hands-free paused", MediaTitle.of(blue.copy(handsFreePaused = true), 0))
        assertEquals("Thinking…", MediaTitle.of(blue.copy(handsFreePaused = true, turnRunning = true, turnStatus = "Thinking…"), 0))
        assertEquals("ready", MediaTitle.of(RecorderState(running = true), 0))
        assertEquals("● 12", MediaTitle.of(blue.copy(phase = Phase.RECORDING), 12))
        assertEquals("◌ connecting", MediaTitle.of(blue.copy(phase = Phase.CONNECTING), 3))
    }

    @Test fun musicModeIsItsOwnLineButALiveTakeStillCounts() {
        assertEquals("music mode", MediaTitle.of(blue.copy(musicMode = true), 0))
        assertEquals("music mode", MediaTitle.of(blue.copy(musicMode = true, handsFreePaused = true), 0))
        assertEquals("● 12", MediaTitle.of(blue.copy(musicMode = true, phase = Phase.RECORDING), 12))
    }
}
