package com.bluesmart.recorder.blue

import androidx.annotation.StringRes
import com.bluesmart.recorder.R

/** What happened to a take, with the phrase shown and spoken for it. */
enum class UploadOutcome(@StringRes val label: Int) {
    SENT(R.string.blue_sent),
    NOT_CONFIGURED(R.string.blue_error_not_configured),
    SERVER_NOT_FOUND(R.string.blue_error_server_not_found),
    NO_CONNECTION(R.string.blue_error_no_connection),
    AGENT_UNAVAILABLE(R.string.blue_error_agent_unavailable),
    AUDIO_REJECTED(R.string.blue_error_audio_rejected),
    STT_OFF(R.string.blue_error_stt_off),
    SERVER_ERROR(R.string.blue_error_server),
    MIC_BLOCKED(R.string.blue_error_mic_blocked),
    TOO_SHORT(R.string.blue_error_too_short),
    RECORDING_FAILED(R.string.blue_error_recording_failed),
    /** The take never crossed the voice threshold — dropped before upload. */
    SILENT(R.string.blue_no_speech),
    ;

    /** Transient failure: worth keeping the take's blob in memory for a manual resend. */
    val retryable: Boolean
        get() = this == NO_CONNECTION || this == SERVER_ERROR || this == AGENT_UNAVAILABLE
}

data class UploadResult(
    val outcome: UploadOutcome,
    /** SystemClock.elapsedRealtime() when the result was produced; also tells two equal outcomes apart. */
    val atElapsed: Long,
    /** Turn id the voice server assigned: the key for matching the reply later. */
    val turnId: String? = null,
    /** Conversation the take joined, as the voice server reported it. */
    val ref: String? = null,
    /** Conversation epoch the take joined (-1 when the server did not say). */
    val conversationVersion: Long = -1,
    /**
     * The voice server's VAD verdict on the uploaded audio: true = speech,
     * false = silence only, null = no report (gate off, old server, or the
     * take was rejected on-device before upload).
     */
    val serverSpeech: Boolean? = null,
    /** Technical detail for the event log. */
    val detail: String? = null,
) {
    val ok: Boolean get() = outcome == UploadOutcome.SENT
}
