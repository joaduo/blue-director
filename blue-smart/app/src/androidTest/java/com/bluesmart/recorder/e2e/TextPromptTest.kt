package com.bluesmart.recorder.e2e

import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.assert
import androidx.compose.ui.text.AnnotatedString
import androidx.test.ext.junit.runners.AndroidJUnit4
import com.bluesmart.recorder.blue.BusState
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TestRule
import org.junit.runner.RunWith

/** The bottom bar's Text prompt toggle opens an input row whose send goes out like a take. */
@Fast
@RunWith(AndroidJUnit4::class)
class TextPromptTest {

    val compose = E2e.composeRule()

    @get:Rule
    val rules: TestRule = E2e.rules(compose) { E2e.agentUrl ?: E2e.DEAD_URL }

    @Test
    fun toggleOpensAndClosesTheInputRow() {
        compose.onNode(hasSetTextAction()).assertDoesNotExist()
        compose.onNodeWithContentDescription("Text prompt").performClick()
        compose.onNode(hasSetTextAction()).assertIsDisplayed()
        compose.onNodeWithContentDescription("Send prompt").assertIsNotEnabled()
        compose.onNodeWithContentDescription("Text prompt").performClick()
        compose.onNode(hasSetTextAction()).assertDoesNotExist()
    }

    @Test
    fun removingTheToggleClosesTheRow() {
        compose.onNodeWithContentDescription("Text prompt").performClick()
        compose.onNode(hasSetTextAction()).assertIsDisplayed()
        compose.navigateTo("Audio")
        compose.onNodeWithContentDescription("Text prompt").performClick()
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Text prompt").assertDoesNotExist()
        compose.onNode(hasSetTextAction()).assertDoesNotExist()
        // Re-adding the toggle starts closed.
        compose.navigateTo("Audio")
        compose.onNodeWithContentDescription("Text prompt").performClick()
        compose.navigateTo("Blue")
        compose.onNodeWithContentDescription("Text prompt").assertIsDisplayed()
        compose.onNode(hasSetTextAction()).assertDoesNotExist()
    }

    @Test
    fun sentPromptReachesTheEchoServer() {
        assumeTrue("no agentUrl argument — run through scripts/e2e_android.sh", E2e.agentUrl != null)
        compose.onNodeWithContentDescription("Secretary bus blue mode off").performClick()
        compose.awaitService(timeoutMs = 20_000) { it.blue && it.bus == BusState.CONNECTED }

        val prompt = "typed prompt ${System.currentTimeMillis()}"
        compose.onNodeWithContentDescription("Text prompt").performClick()
        compose.onNode(hasSetTextAction()).performTextInput(prompt)
        compose.onNodeWithContentDescription("Send prompt").performClick()
        // Cleared and ready for the next message.
        compose.onNode(hasSetTextAction())
            .assert(SemanticsMatcher.expectValue(SemanticsProperties.EditableText, AnnotatedString("")))
        // The echo secretary answers verbatim: the prompt shows in the chat
        // through the bus (the user bubble and/or the echoed reply).
        compose.waitUntil(20_000) {
            compose.onAllNodesWithText(prompt, substring = true).fetchSemanticsNodes().isNotEmpty()
        }
    }
}
