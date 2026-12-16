package com.bluesmart.recorder.e2e

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.performClick
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.bluesmart.recorder.blue.BusState
import org.junit.Assume.assumeTrue
import org.junit.Before
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestRule
import org.junit.runner.RunWith

/** Blue mode against the echo secretary the runner started: the bus connects. */
@Fast
@RunWith(AndroidJUnit4::class)
class ConnectionTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose) { E2e.agentUrl ?: E2e.DEAD_URL }

    @Before
    fun needsServer() {
        assumeTrue("no agentUrl argument — run through scripts/e2e_android.sh", E2e.agentUrl != null)
    }

    @Test
    fun busConnectsToTheEchoServer() {
        compose.onNodeWithContentDescription("Secretary bus blue mode off").performClick()
        compose.awaitService(timeoutMs = 20_000) { it.blue && it.bus == BusState.CONNECTED }
        compose.onNodeWithContentDescription("Secretary bus connected").assertIsDisplayed()
    }
}

/** Blue mode with nothing listening at the server URL: the bus shows offline with the reason. */
@Fast
@RunWith(AndroidJUnit4::class)
class NoServerTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose) { E2e.DEAD_URL }

    @Test
    fun busShowsOffline() {
        compose.onNodeWithContentDescription("Secretary bus blue mode off").performClick()
        compose.awaitService(timeoutMs = 20_000) { it.blue && it.bus == BusState.OFFLINE && it.busError != null }
        compose.onNodeWithContentDescription("Secretary bus offline", substring = true).assertIsDisplayed()
    }
}
