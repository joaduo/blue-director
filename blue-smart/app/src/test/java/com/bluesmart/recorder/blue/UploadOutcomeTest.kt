package com.bluesmart.recorder.blue

import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class UploadOutcomeTest {

    private val retryable = setOf(
        UploadOutcome.NO_CONNECTION,
        UploadOutcome.SERVER_ERROR,
        UploadOutcome.AGENT_UNAVAILABLE,
    )

    @Test fun transientOutcomesAreRetryable() {
        retryable.forEach { assertTrue("$it", it.retryable) }
    }

    @Test fun theRestAreNotRetryable() {
        UploadOutcome.entries.filter { it !in retryable }.forEach { assertFalse("$it", it.retryable) }
    }
}
