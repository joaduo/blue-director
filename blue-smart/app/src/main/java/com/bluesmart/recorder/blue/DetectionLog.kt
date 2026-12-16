package com.bluesmart.recorder.blue

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update

/**
 * One finished take's detection outcome: what the on-device filter decided
 * (the [outcome]) and, when the take was uploaded, what the voice server's
 * VAD reported ([serverSpeech]). The hands-free screen reads the recent
 * entries and the filter's success rate from this.
 */
data class Detection(
    /** Wall time (ms) — for display. */
    val atMs: Long,
    val outcome: UploadOutcome,
    /** Server VAD verdict: true = speech, false = silence only, null = no report. */
    val serverSpeech: Boolean?,
) {
    /** The take reached the server and its VAD heard only silence — an on-device false positive. */
    val slippedThrough: Boolean get() = serverSpeech == false
}

/** Recent detection verdicts of finished takes; memory only, filled while blue mode runs. */
object DetectionLog {

    const val MAX_ENTRIES = 20

    private val _entries = MutableStateFlow<List<Detection>>(emptyList())
    val entries: StateFlow<List<Detection>> = _entries.asStateFlow()

    fun add(upload: UploadResult) = _entries.update {
        (it + Detection(System.currentTimeMillis(), upload.outcome, upload.serverSpeech))
            .takeLast(MAX_ENTRIES)
    }
}
