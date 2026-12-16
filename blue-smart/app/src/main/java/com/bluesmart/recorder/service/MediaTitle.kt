package com.bluesmart.recorder.service

/**
 * The media title — the watch's line, the lockscreen player and the
 * notification panel's marquee. Kept short: a Vivosmart shows only a
 * handful of characters, so no "blue —" prefix and the take is a bare
 * seconds counter.
 */
object MediaTitle {

    fun of(state: RecorderState, elapsedSeconds: Long): String {
        val blue = state.mode == ServiceMode.BLUE
        return when {
            state.connecting -> "◌ connecting"
            state.recording -> recording(elapsedSeconds, state.secondsLeft)
            blue && state.musicMode -> "music mode"
            blue && state.handsFreePaused && !state.turnRunning -> "hands-free paused"
            blue -> state.turnStatus ?: "ready"
            else -> "ready"
        }
    }

    /**
     * "●  7", "● 42", "●123" — seconds padded to 3. In the last stretch
     * before the take limit the counter turns into the countdown to the
     * automatic cut: "● -15" … "●  -1".
     */
    fun recording(elapsedSeconds: Long, secondsLeft: Int?): String =
        if (secondsLeft != null) "● %3d".format(-secondsLeft) else "●%3d".format(elapsedSeconds)
}
