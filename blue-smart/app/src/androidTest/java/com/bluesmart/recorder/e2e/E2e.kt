package com.bluesmart.recorder.e2e

import android.Manifest
import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.compose.ui.test.junit4.AndroidComposeTestRule
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.test.ext.junit.rules.ActivityScenarioRule
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.rule.GrantPermissionRule
import com.bluesmart.recorder.MainActivity
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.env
import com.bluesmart.recorder.blue.mediaButtons
import com.bluesmart.recorder.blue.setServerUrl
import com.bluesmart.recorder.service.RecorderState
import com.bluesmart.recorder.service.RecordingMediaService
import com.bluesmart.recorder.service.ServiceStatus
import org.junit.rules.ExternalResource
import org.junit.rules.RuleChain
import org.junit.rules.TestRule

/** Shared setup of the instrumented e2e tests (scripts/e2e_android.sh). */
object E2e {

    /** Nothing listens here on the device — the "no server" case, and the default so no test reaches a real stack. */
    const val DEAD_URL = "http://127.0.0.1:9"

    /**
     * Base URL of the echo secretary the runner started (reached through
     * `adb reverse`, so it is the device's loopback); null when the tests
     * run without the runner.
     */
    val agentUrl: String?
        get() = InstrumentationRegistry.getArguments().getString("agentUrl")?.takeIf { it.isNotBlank() }

    val context: Context get() = InstrumentationRegistry.getInstrumentation().targetContext

    private val permissions = buildList {
        add(Manifest.permission.RECORD_AUDIO)
        add(Manifest.permission.SEND_SMS)
        add(Manifest.permission.RECEIVE_SMS)
        add(Manifest.permission.READ_PHONE_STATE)
        add(Manifest.permission.READ_PHONE_NUMBERS)
        if (Build.VERSION.SDK_INT >= 33) add(Manifest.permission.POST_NOTIFICATIONS)
        if (Build.VERSION.SDK_INT >= 31) add(Manifest.permission.BLUETOOTH_CONNECT)
    }

    /**
     * Permissions granted up front (no system dialog), a clean prefs file
     * pointing the dev env at [serverUrl], then the activity. After each
     * test the service is stopped so the next one starts from scratch.
     */
    fun rules(
        compose: AndroidComposeTestRule<ActivityScenarioRule<MainActivity>, MainActivity>,
        serverUrl: () -> String = { DEAD_URL },
    ): TestRule = RuleChain
        .outerRule(GrantPermissionRule.grant(*permissions.toTypedArray()))
        .around(CleanState(serverUrl))
        .around(compose)

    fun composeRule() = createAndroidComposeRule<MainActivity>()

    private class CleanState(private val serverUrl: () -> String) : ExternalResource() {
        override fun before() {
            stopService()
            context.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE).edit().clear().commit()
            BluePrefs(context).apply {
                env = "dev"
                setServerUrl("dev", serverUrl())
                // The silent-loop session would grab the emulator's media keys; not under test here.
                mediaButtons = false
            }
        }

        override fun after() = stopService()
    }

    fun stopService() {
        context.stopService(Intent(context, RecordingMediaService::class.java))
        waitFor(10_000) { !ServiceStatus.current.running }
    }

    /** Polls [condition] off the main thread — for state the service owns. */
    fun waitFor(timeoutMs: Long, condition: () -> Boolean) {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (!condition()) {
            if (System.currentTimeMillis() > deadline) {
                throw AssertionError("timed out after ${timeoutMs}ms; service state: ${ServiceStatus.current}")
            }
            Thread.sleep(100)
        }
    }
}

typealias MainRule = AndroidComposeTestRule<ActivityScenarioRule<MainActivity>, MainActivity>

/** Waits until the service reports a state matching [condition]. */
fun MainRule.awaitService(timeoutMs: Long = 10_000, condition: (RecorderState) -> Boolean) {
    E2e.waitFor(timeoutMs) { condition(ServiceStatus.current) }
    waitForIdle()
}

/** Opens the right-hand drawer and picks [screen] ("Blue", "Audio", "Voice", "Connection", "Log"). */
fun MainRule.navigateTo(screen: String) {
    onNodeWithContentDescription("Open menu").performClick()
    onNodeWithText(screen).performClick()
    waitForIdle()
}
