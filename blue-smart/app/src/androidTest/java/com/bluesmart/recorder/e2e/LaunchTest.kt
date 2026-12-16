package com.bluesmart.recorder.e2e

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.bluesmart.recorder.service.ServiceStatus
import org.junit.Assert.assertFalse
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestRule
import org.junit.runner.RunWith

/** The activity starts on the hands-free screen and the drawer's "Blue" entry leads back to it. */
@Fast
@RunWith(AndroidJUnit4::class)
class LaunchTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose)

    @Test
    fun blueScreenRenders() {
        compose.onNodeWithContentDescription("Secretary bus blue mode off").assertIsDisplayed()
        compose.onNodeWithContentDescription("Hands-free conversation").assertIsDisplayed()
        compose.onNodeWithContentDescription("Quick settings").assertIsDisplayed()
        compose.onNodeWithContentDescription("Media keys").assertIsDisplayed()
        compose.onNodeWithText("●").assertIsDisplayed()
        compose.onNodeWithContentDescription("Open menu").assertIsDisplayed()
        assertFalse("service must not start by itself", ServiceStatus.current.running)
    }

    @Test
    fun handsFreeScreenRenders() {
        compose.navigateTo("Voice")
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Secretary bus blue mode off").assertIsDisplayed()
        compose.onNodeWithContentDescription("Hands-free conversation").assertIsDisplayed()
        compose.onNodeWithContentDescription("Quick settings").assertIsDisplayed()
        compose.onNodeWithContentDescription("Media keys").assertIsDisplayed()
        compose.onNodeWithText("●").assertIsDisplayed()
    }
}
