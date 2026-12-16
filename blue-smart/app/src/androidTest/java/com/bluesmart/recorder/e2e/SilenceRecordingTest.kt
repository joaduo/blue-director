package com.bluesmart.recorder.e2e

import android.os.SystemClock
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.bluesmart.recorder.blue.UploadOutcome
import com.bluesmart.recorder.service.Phase
import com.bluesmart.recorder.service.ServiceStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestRule
import org.junit.runner.RunWith

/**
 * A few seconds of the emulator's mic (silence) go through the whole take
 * cycle. No transcription is expected: the take is rejected on-device.
 */
@Fast
@RunWith(AndroidJUnit4::class)
class SilenceRecordingTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose)

    @Test
    fun silentTakeIsRecordedAndDropped() {
        compose.onNodeWithText("●").performClick()
        compose.awaitService { it.blue && it.phase == Phase.RECORDING }

        Thread.sleep(3_000)
        val state = ServiceStatus.current
        assertEquals("still recording after 3 s", Phase.RECORDING, state.phase)
        assertTrue(SystemClock.elapsedRealtime() - state.startedAtElapsed >= 2_500)
        compose.onNodeWithText("00:0", substring = true).assertIsDisplayed()

        compose.onNodeWithContentDescription("Stop and send").performClick()
        compose.awaitService { it.phase == Phase.IDLE && it.lastUpload != null && it.uploads == 0 }
        compose.onNodeWithText("●").assertIsDisplayed()

        // Silence (or a muted emulator mic) never reaches the server.
        val outcome = ServiceStatus.current.lastUpload?.outcome
        assertTrue(
            "unexpected outcome $outcome",
            outcome == UploadOutcome.SILENT || outcome == UploadOutcome.MIC_BLOCKED,
        )
    }
}
