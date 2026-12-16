package com.bluesmart.recorder.e2e

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.BusState
import com.bluesmart.recorder.blue.ChatMark
import com.bluesmart.recorder.blue.ChatRole
import com.bluesmart.recorder.service.Phase
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestRule
import org.junit.runner.RunWith

/**
 * The echo ACP agent's directives end to end through the app's text
 * prompt (the runner stands up a real secagent sidecar): `!reply`'s
 * fixed text, `!sleep`'s held turn + the record-button interrupt,
 * `!fail`'s error surface, and a prompt queued behind the held turn —
 * `turn_queued`'s bubble, its armed two-tap drop, and the
 * `turn_unqueued` it answers.
 */
@Fast
@RunWith(AndroidJUnit4::class)
class EchoDirectivesTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose) { E2e.agentUrl ?: E2e.DEAD_URL }

    /** Blue mode on and the bus connected; skipped without the runner's agent. */
    private fun connect() {
        assumeTrue("no agentUrl argument — run through scripts/e2e_android.sh", E2e.agentUrl != null)
        compose.onNodeWithContentDescription("Secretary bus blue mode off").performClick()
        compose.awaitService(timeoutMs = 20_000) { it.blue && it.bus == BusState.CONNECTED }
    }

    /** The bottom bar's text row: opens on demand, sends verbatim. */
    private fun sendPrompt(text: String) {
        if (compose.onAllNodes(hasSetTextAction()).fetchSemanticsNodes().isEmpty()) {
            compose.onNodeWithContentDescription("Text prompt").performClick()
        }
        compose.onNode(hasSetTextAction()).performTextInput(text)
        compose.onNodeWithContentDescription("Send prompt").performClick()
    }

    @Test
    fun replyDirectiveReturnsTheFixedText() {
        connect()
        val tag = "fixed-reply-${System.currentTimeMillis()}"
        sendPrompt("!reply $tag")
        compose.waitUntil(20_000) {
            BlueChat.state.value.messages.any { it.role == ChatRole.AGENT && it.text.contains(tag) }
        }
    }

    @Test
    fun failDirectiveMarksTheTurnAsError() {
        connect()
        sendPrompt("!fail e2e injected fault")
        // turn_end {error} marks the turn's last bubble — the prompt's own.
        compose.waitUntil(20_000) {
            BlueChat.state.value.messages.any { ChatMark.ERROR in it.marks }
        }
        compose.onNodeWithText("The agent failed").assertIsDisplayed()
    }

    @Test
    fun sleepDirectiveHoldsTheTurnAndTheRecordButtonInterrupts() {
        connect()
        sendPrompt("!sleep 25 held turn")
        compose.awaitService(timeoutMs = 15_000) { it.turnRunning }

        // The barge-in: the record button interrupts the reply and opens a take.
        compose.onNodeWithText("●").performClick()
        compose.awaitService(timeoutMs = 10_000) { it.phase == Phase.RECORDING }
        compose.waitUntil(15_000) {
            BlueChat.state.value.messages.any { ChatMark.INTERRUPTED in it.marks }
        }

        // The take it opened is discarded — silence never reaches the server.
        compose.onNodeWithContentDescription("Cancel take").performClick()
        compose.awaitService { it.phase == Phase.IDLE }
    }

    @Test
    fun promptBehindAHeldTurnQueuesAndDropsOnDemand() {
        connect()
        sendPrompt("!sleep 15 first turn")
        compose.awaitService(timeoutMs = 15_000) { it.turnRunning }

        // A prompt sent while the conversation is busy waits server-side:
        // its own bubble, queued behind the running turn.
        val queued = "queued prompt ${System.currentTimeMillis()}"
        sendPrompt(queued)
        compose.waitUntil(15_000) {
            BlueChat.state.value.messages.any { it.queued && it.text == queued }
        }
        compose.onNodeWithText("queued #1", substring = true).assertIsDisplayed()

        // The armed two-tap: first tap warns, the second unqueues it —
        // it never runs.
        compose.onNodeWithText(queued).performClick()
        compose.onNodeWithText("tap again to drop", substring = true).assertIsDisplayed()
        compose.onNodeWithText(queued).performClick()
        compose.waitUntil(15_000) {
            BlueChat.state.value.messages.none { it.text == queued }
        }
        compose.onNodeWithText(queued).assertDoesNotExist()

        // The held turn finishes on its own — its reply lands after the sleep.
        compose.waitUntil(25_000) {
            BlueChat.state.value.messages.any {
                it.role == ChatRole.AGENT && it.text.contains("first turn")
            }
        }
        compose.awaitService(timeoutMs = 15_000) { !it.turnRunning }
    }
}
