package com.bluesmart.recorder.service

/** The typed-prompt row's send path (RecordingMediaService.ACTION_TEXT_PROMPT). */
object TextPrompt {
    /** The prompt to submit, trimmed; null when there is nothing to send. */
    fun clean(raw: String?): String? = raw?.trim()?.takeIf { it.isNotEmpty() }
}
