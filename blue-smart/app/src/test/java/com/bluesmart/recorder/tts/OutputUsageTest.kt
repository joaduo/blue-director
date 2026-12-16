package com.bluesmart.recorder.tts

import org.junit.Assert.assertEquals
import org.junit.Test

class OutputUsageTest {

    @Test fun linkActiveForcesTheCallChannel() {
        for (configured in OutputUsage.entries) {
            assertEquals(OutputUsage.VOICE_COMMUNICATION, OutputUsage.resolve(configured, callLinkActive = true))
        }
    }

    @Test fun linkClosedKeepsTheConfiguredChannel() {
        for (configured in OutputUsage.entries) {
            assertEquals(configured, OutputUsage.resolve(configured, callLinkActive = false))
        }
    }
}
