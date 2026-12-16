package com.bluesmart.recorder.service

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Test

class TextPromptTest {

    @Test
    fun promptIsTrimmed() {
        assertEquals("open https://example.com", TextPrompt.clean("  open https://example.com \n"))
    }

    @Test
    fun blankOrMissingPromptSendsNothing() {
        assertNull(TextPrompt.clean(null))
        assertNull(TextPrompt.clean(""))
        assertNull(TextPrompt.clean(" \t\n"))
    }

    @Test
    fun textPromptActionAndExtraAreDistinct() {
        val actions = listOf(
            RecordingMediaService.ACTION_START, RecordingMediaService.ACTION_TOGGLE,
            RecordingMediaService.ACTION_CANCEL, RecordingMediaService.ACTION_RETRY,
            RecordingMediaService.ACTION_INTERRUPT, RecordingMediaService.ACTION_STOP,
        )
        actions.forEach { assertNotEquals(it, RecordingMediaService.ACTION_TEXT_PROMPT) }
        assertEquals("com.bluesmart.recorder.extra.TEXT", RecordingMediaService.EXTRA_TEXT)
    }
}
