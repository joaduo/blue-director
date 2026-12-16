package com.bluesmart.recorder.e2e

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BusState
import com.bluesmart.recorder.blue.focusRef
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestRule
import org.junit.runner.RunWith

/**
 * The conversations dropdown's "New conversation" row. The echo secagent
 * answers `GET /secretary/models` (empty `models`, the full `agents`
 * catalog), so the probe succeeds, the agent/model tune icon lands, and
 * its dialog offers echo with only the agent default for a model. Plus
 * the link toggle: independent (decoupled) focus, a create that moves
 * only this phone, and the deleted-focus fallback.
 */
@Fast
@RunWith(AndroidJUnit4::class)
class ConversationPickerTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose) { E2e.agentUrl ?: E2e.DEAD_URL }

    @Test
    fun newConversationRowCreatesOnEcho() {
        assumeTrue("no agentUrl argument — run through scripts/e2e_android.sh", E2e.agentUrl != null)
        compose.onNodeWithContentDescription("Secretary bus blue mode off").performClick()
        compose.awaitService(timeoutMs = 20_000) { it.blue && it.bus == BusState.CONNECTED }
        val before = BlueChat.state.value.conversationRef

        compose.onNodeWithContentDescription("Switch conversation").performClick()
        compose.waitUntil(10_000) {
            compose.onAllNodesWithText("Loading…").fetchSemanticsNodes().isEmpty()
        }
        // The probe answered — the tune icon lands (echo lists no
        // models, but the agents catalog is real).
        compose.waitUntil(10_000) {
            compose.onAllNodesWithContentDescription("Pick agent and model")
                .fetchSemanticsNodes().isNotEmpty()
        }
        // Its dialog offers the echo agent; cancel keeps the bare row.
        compose.onNodeWithContentDescription("Pick agent and model").performClick()
        compose.waitUntil(5_000) {
            compose.onAllNodesWithText("Create").fetchSemanticsNodes().isNotEmpty()
        }
        compose.onNodeWithText("Cancel").performClick()
        compose.waitForIdle()

        compose.onNodeWithContentDescription("Switch conversation").performClick()
        compose.onNodeWithText("New conversation").assertIsDisplayed()
        compose.onNodeWithText("New conversation").performClick()
        compose.waitUntil(20_000) {
            BlueChat.state.value.conversationRef.let { it != null && it != before }
        }
        // The fresh conversation renders the empty state.
        assertTrue(BlueChat.state.value.messages.isEmpty())
        compose.onNodeWithText("Messages appear here as they arrive").assertIsDisplayed()
    }

    @Test
    fun independentFocusCreatesWithoutMovingTheServerAndFallsBackOnDelete() {
        assumeTrue("no agentUrl argument — run through scripts/e2e_android.sh", E2e.agentUrl != null)
        compose.onNodeWithContentDescription("Secretary bus blue mode off").performClick()
        compose.awaitService(timeoutMs = 20_000) { it.blue && it.bus == BusState.CONNECTED }
        compose.waitUntil(10_000) { BlueChat.state.value.conversationRef != null }
        val server = BlueChat.state.value.conversationRef!!

        // Decouple on the conversation shown: no visible move, the pin persists.
        compose.onNodeWithContentDescription("Following server conversation").performClick()
        compose.waitUntil(10_000) { BlueChat.state.value.focusPinned }
        assertEquals(server, BlueChat.state.value.conversationRef)
        assertEquals(server, BluePrefs(E2e.context).focusRef("dev"))
        compose.onNodeWithContentDescription("Independent conversation").assertIsDisplayed()

        // A decoupled create (activate:false): only this phone moves.
        compose.onNodeWithContentDescription("Switch conversation").performClick()
        compose.waitUntil(10_000) {
            compose.onAllNodesWithText("Loading…").fetchSemanticsNodes().isEmpty()
        }
        compose.waitForIdle()
        compose.onNodeWithText("New conversation").performClick()
        compose.waitUntil(20_000) {
            BlueChat.state.value.conversationRef.let { it != null && it != server }
        }
        val created = BlueChat.state.value.conversationRef!!
        assertTrue(BlueChat.state.value.focusPinned)
        assertEquals(server, BlueChat.state.value.serverRef)
        assertEquals(created, BluePrefs(E2e.context).focusRef("dev"))

        // Deleting the pinned conversation: still independent, re-pinned to the server-current one.
        compose.onNodeWithContentDescription("Delete conversation").performClick()
        compose.waitForIdle()
        compose.onNodeWithContentDescription("Delete conversation").performClick()
        compose.waitUntil(20_000) { BlueChat.state.value.conversationRef == server }
        assertTrue(BlueChat.state.value.focusPinned)
        assertEquals(server, BluePrefs(E2e.context).focusRef("dev"))

        // Follow the server again.
        compose.onNodeWithContentDescription("Independent conversation").performClick()
        compose.waitUntil(10_000) { !BlueChat.state.value.focusPinned }
        assertEquals(server, BlueChat.state.value.conversationRef)
        assertEquals(null, BluePrefs(E2e.context).focusRef("dev"))
    }
}
