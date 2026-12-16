package com.bluesmart.recorder.blue

/**
 * Hands-free helpers shared by the take pipeline — pure logic so unit tests
 * can drive them without Android. Mirrors the web client's hands-free loop
 * (`VoiceModeButton.vue` + `useMicRecorder.ts` makeFrameHandler).
 */
object HandsFree {

    /** Voice commands that cut the loop — the take is dropped, no turn is sent. */
    private val STOP_WORDS = setOf("stop", "parar")

    /** Lowercased, punctuation and spaces stripped — "Stop!" and "parar." match. */
    fun isStopWord(text: String): Boolean =
        text.lowercase().replace(Regex("[\\p{P}\\p{Zs}]+"), "") in STOP_WORDS

    /** What the VAD decided for the take in flight. */
    enum class Event {
        /** Post-voice silence hit [Vad.silenceMs] — close the take and send it. */
        END_OF_SPEECH,

        /** No voice at all within [Vad.silenceMs] — discard the take. */
        NO_SPEECH,
    }

    /**
     * Per-take voice activity detector fed the gate's per-frame voice
     * decision. One window rules both cases: [silenceMs] of quiet means the
     * phrase is over — sent if there was voice, discarded if it never
     * started. [startElapsed] and
     * [onFrame]'s `nowElapsed` are `SystemClock.elapsedRealtime()`-style
     * times, so tests can use any base.
     */
    class Vad(
        private val silenceMs: Long,
        private val startElapsed: Long,
    ) {
        var fired = false
            private set
        /** The take has had voice — reaching the cutoff sends instead of discarding. */
        var voiced = false
            private set
        private var silenceStart = 0L

        /**
         * Silence accumulated toward the current cutoff: the post-voice run,
         * or the whole stretch since the take opened while it stays voiceless.
         */
        var quietMs = 0L
            private set

        /** The cutoff [quietMs] approaches — the same window before and after voice. */
        val quietLimitMs: Long get() = silenceMs

        /** Current post-voice silence run — the meter shows how close the cut is. */
        var silenceRunMs = 0L
            private set

        /** One frame's voice decision at [nowElapsed]. Returns the event once, then stays [fired]. */
        fun onFrame(voice: Boolean, nowElapsed: Long): Event? {
            if (fired) return null
            val event = when {
                voice -> {
                    voiced = true
                    silenceStart = 0L
                    silenceRunMs = 0L
                    quietMs = 0L
                    null
                }
                voiced -> {
                    if (silenceStart == 0L) silenceStart = nowElapsed
                    silenceRunMs = nowElapsed - silenceStart
                    quietMs = silenceRunMs
                    if (silenceRunMs >= silenceMs) Event.END_OF_SPEECH else null
                }
                else -> {
                    quietMs = nowElapsed - startElapsed
                    if (quietMs >= silenceMs) Event.NO_SPEECH else null
                }
            }
            if (event != null) fired = true
            return event
        }
    }
}
