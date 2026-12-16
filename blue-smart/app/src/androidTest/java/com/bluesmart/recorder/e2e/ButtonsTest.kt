package com.bluesmart.recorder.e2e

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performScrollTo
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.QuickPanel
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.blue.bottomButtons
import com.bluesmart.recorder.blue.handsFree
import com.bluesmart.recorder.blue.muted
import com.bluesmart.recorder.blue.quickSections
import com.bluesmart.recorder.blue.speakSent
import com.bluesmart.recorder.service.Phase
import com.bluesmart.recorder.service.ServiceMode
import com.bluesmart.recorder.service.ServiceStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestRule
import org.junit.runner.RunWith

/** The buttons drive the service and the UI follows its state. */
@Fast
@RunWith(AndroidJUnit4::class)
class ButtonsTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose)

    @Test
    fun serviceToggleStartsAndStopsBlueMode() {
        compose.onNodeWithContentDescription("Secretary bus blue mode off").performClick()
        compose.awaitService { it.running && it.mode == ServiceMode.BLUE }
        compose.onNodeWithContentDescription("Secretary bus blue mode off").assertDoesNotExist()

        compose.onNodeWithContentDescription("Secretary bus", substring = true).performClick()
        compose.awaitService { !it.running }
        compose.onNodeWithContentDescription("Secretary bus blue mode off").assertIsDisplayed()
    }

    @Test
    fun recordButtonStartsAndStopsATake() {
        compose.onNodeWithText("●").performClick()
        compose.awaitService { it.blue && it.phase == Phase.RECORDING }
        compose.onNodeWithContentDescription("Stop and send").assertIsDisplayed()
        compose.onNodeWithText("00:0", substring = true).assertIsDisplayed()

        compose.onNodeWithContentDescription("Stop and send").performClick()
        compose.awaitService { it.phase == Phase.IDLE }
        compose.onNodeWithText("●").assertIsDisplayed()
    }

    @Test
    fun cancelDiscardsTheTake() {
        compose.navigateTo("Blue")
        val before = ServiceStatus.current.lastUpload
        compose.onNodeWithText("●").performClick()
        compose.awaitService { it.phase == Phase.RECORDING }

        compose.onNodeWithContentDescription("Cancel take").performClick()
        compose.awaitService { it.phase == Phase.IDLE }
        compose.onNodeWithContentDescription("Cancel take").assertDoesNotExist()
        compose.onNodeWithText("●").assertIsDisplayed()
        // Discarded, not sent: no new upload result.
        assertEquals(before, ServiceStatus.current.lastUpload)
        assertEquals(0, ServiceStatus.current.uploads)
    }

    @Test
    fun handsFreeToggleFlipsTheLoop() {
        compose.navigateTo("Blue")
        val prefs = BluePrefs(E2e.context)
        assertFalse(prefs.handsFree)

        compose.onNodeWithContentDescription("Hands-free conversation").performClick()
        compose.waitUntil(5_000) { prefs.handsFree }
        assertTrue(prefs.handsFree)
        // The loop alone does not open the mic.
        assertEquals(Phase.IDLE, ServiceStatus.current.phase)

        compose.onNodeWithContentDescription("Hands-free conversation").performClick()
        compose.waitUntil(5_000) { !prefs.handsFree }
        assertFalse(prefs.handsFree)
    }

    @Test
    fun handsFreeSettingsOpenAndClose() {
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Measure the mic level").assertDoesNotExist()
        compose.onNodeWithContentDescription("Quick settings").performClick()
        compose.onNodeWithContentDescription("Measure the mic level").assertExists()
        compose.onNodeWithContentDescription("Quick settings").performClick()
        compose.onNodeWithContentDescription("Measure the mic level").assertDoesNotExist()
        assertNull(ServiceStatus.current.lastUpload?.takeIf { it.ok })
    }

    @Test
    fun quickSettingsMirrorTheDefaultSections() {
        // Defaults: Bottom bar, Takes, Voice detection and Environment are pinned.
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Quick settings").performClick()
        compose.onNodeWithText("Quick toggles next to the record button").assertExists()
        compose.onNodeWithText("Hands Free").assertExists()
        compose.onNodeWithContentDescription("Measure the mic level").assertExists()
        compose.onNodeWithText("dev: not checked").assertExists()
        compose.onNodeWithText("Different while Blue speaks").assertDoesNotExist()
    }

    @Test
    fun unpinningEverySectionRemovesTheGear() {
        val prefs = BluePrefs(E2e.context)
        compose.navigateTo("Audio")
        listOf("Bottom bar", "Takes", "Voice detection").forEach {
            compose.onNodeWithContentDescription("Hide $it from quick settings")
                .performScrollTo()
                .performClick()
        }
        compose.navigateTo("Connection")
        compose.onNodeWithContentDescription("Hide Environment from quick settings")
            .performScrollTo()
            .performClick()
        compose.navigateTo("SMS settings")
        // The SMS screen's own sections: "SMS" and its "Bottom bar" —
        // distinct from the Audio screen's same-named section.
        listOf("SMS", "Bottom bar").forEach {
            compose.onNodeWithContentDescription("Hide $it from quick settings")
                .performScrollTo()
                .performClick()
        }
        compose.waitUntil(5_000) { prefs.quickSections(QuickPanel.BLUE).isEmpty() }
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Quick settings").assertDoesNotExist()
    }

    @Test
    fun environmentSectionMirrorsPickerAndCheckIntoQuickSettings() {
        // Environment is pinned by default: its picker and server check sit in the panel.
        compose.navigateTo("Blue")
        compose.onNodeWithText("dev: not checked").assertDoesNotExist()
        compose.onNodeWithContentDescription("Quick settings").performClick()
        compose.onNodeWithText("beta").performScrollTo().assertIsDisplayed()
        compose.onNodeWithText("dev: not checked").assertExists()
        compose.onNodeWithContentDescription("Check server").assertExists()
    }

    @Test
    fun pinningCredentialsMirrorsItIntoQuickSettings() {
        compose.navigateTo("Connection")
        val prefs = BluePrefs(E2e.context)
        compose.onNodeWithContentDescription("Show Credentials in quick settings")
            .performScrollTo()
            .performClick()
        compose.waitUntil(5_000) { QuickSection.CREDENTIALS in prefs.quickSections(QuickPanel.BLUE) }
        compose.navigateTo("Blue")
        compose.onNodeWithText("Server URL (dev)").assertDoesNotExist()
        compose.onNodeWithContentDescription("Quick settings").performClick()
        compose.onNodeWithText("Server URL (dev)").performScrollTo().assertIsDisplayed()
        compose.onNodeWithText("Password (beta)").assertExists()
    }

    @Test
    fun pinningAVoiceSectionMirrorsItIntoQuickSettings() {
        compose.navigateTo("Voice")
        val prefs = BluePrefs(E2e.context)
        compose.onNodeWithContentDescription("Show Replies in quick settings").performScrollTo().performClick()
        compose.waitUntil(5_000) { QuickSection.REPLIES in prefs.quickSections(QuickPanel.BLUE) }
        compose.navigateTo("Blue")
        compose.onNodeWithText("Say \"Sent\" after each take").assertDoesNotExist()
        compose.onNodeWithContentDescription("Quick settings").performClick()
        compose.onNodeWithText("Say \"Sent\" after each take").performScrollTo().assertIsDisplayed()
        // The panel's switch writes the same pref the Voice screen does.
        val before = prefs.speakSent
        compose.onNodeWithContentDescription("Say \"Sent\" after each take").performScrollTo().performClick()
        compose.waitUntil(5_000) { prefs.speakSent != before }
    }

    @Test
    fun pinningTheLogMirrorsItIntoQuickSettings() {
        compose.navigateTo("Log")
        compose.onNodeWithContentDescription("Show Log in quick settings").performClick()
        compose.waitUntil(5_000) {
            QuickSection.LOG in BluePrefs(E2e.context).quickSections(QuickPanel.BLUE)
        }
        compose.onNodeWithContentDescription("Hide Log from quick settings").assertExists()
    }

    @Test
    fun bottomBarPickerHidesTheQuickToggles() {
        compose.navigateTo("Audio")
        compose.onNodeWithContentDescription("Media keys").performClick()
        compose.onNodeWithContentDescription("Hands-free").performClick()
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Media keys").assertDoesNotExist()
        compose.onNodeWithContentDescription("Hands-free conversation").assertDoesNotExist()
        // The record button always stays.
        compose.onNodeWithText("●").assertIsDisplayed()
    }

    @Test
    fun gearCanLeaveTheBottomRow() {
        val prefs = BluePrefs(E2e.context)
        compose.navigateTo("Audio")
        compose.onNodeWithContentDescription("Settings gear").performScrollTo().performClick()
        compose.waitUntil(5_000) { BottomBarButton.SETTINGS_GEAR !in prefs.bottomButtons }
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Quick settings").assertDoesNotExist()
        // The sections stay pinned — the settings screens can bring the gear back.
        assertTrue(prefs.quickSections(QuickPanel.BLUE).isNotEmpty())
        compose.onNodeWithText("●").assertIsDisplayed()
    }

    @Test
    fun quickSettingsBackReturnsToTheChat() {
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Quick settings").performClick()
        compose.onNodeWithContentDescription("Measure the mic level").assertExists()
        compose.onNodeWithContentDescription("Back").performClick()
        compose.onNodeWithContentDescription("Measure the mic level").assertDoesNotExist()
        compose.onNodeWithText("●").assertIsDisplayed()
    }

    @Test
    fun muteSuspendsHandsFreeWithoutClearingIt() {
        compose.navigateTo("Blue")
        val prefs = BluePrefs(E2e.context)
        compose.onNodeWithContentDescription("Hands-free conversation").performClick()
        compose.waitUntil(5_000) { prefs.handsFree }

        compose.onNodeWithContentDescription("Mute").performClick()
        compose.waitUntil(5_000) { prefs.muted }
        // Mute suspends the loop — the pref stays selected.
        assertTrue(BluePrefs(E2e.context).muted)
        assertTrue(BluePrefs(E2e.context).handsFree)
        // Suspended reads as selected but takes no tap.
        compose.onNodeWithContentDescription("Hands-free conversation").assertIsNotEnabled()

        compose.onNodeWithContentDescription("Mute").performClick()
        compose.waitUntil(5_000) { !prefs.muted }
        compose.onNodeWithContentDescription("Hands-free conversation").assertIsEnabled()
    }
}
