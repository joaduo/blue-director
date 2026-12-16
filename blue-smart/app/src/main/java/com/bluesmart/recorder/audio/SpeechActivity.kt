package com.bluesmart.recorder.audio

/**
 * Per-take voice/silence decider on the frame RMS stream — the on-device
 * half of the silence filter (the other half is the voice server's VAD
 * report). A fixed threshold alone is fragile: in a quiet room noise
 * reads as voice and in a loud one speech never reaches the cut. Two
 * cheap corrections, a few floats per frame — the filter runs whenever a
 * take is open, so it must stay that cheap:
 *
 * - Noise floor: an asymmetric tracker of every frame's RMS. It follows
 *   drops fast (the gaps between words sit at ambient, so it snaps to
 *   them) and creeps up slowly, so sustained loudness — a fan, a street —
 *   raises the estimate while speech, which always dips back to ambient,
 *   does not. Voice must clear `floor * FLOOR_FACTOR`: the effective
 *   threshold rises on its own when the room is loud.
 * - Hysteresis: voice opens at [enterRms] but only closes below
 *   [exitRms], so the tail of a soft syllable does not flick the gate
 *   shut between words.
 *
 * [minRms] is the user's silence-threshold setting (RMS 0-1): it is both
 * the threshold's floor and the bound of the adaptation — the effective
 * enter threshold never exceeds minRms * ENTER_CAP, so a loud room
 * cannot push the cut out of reach; lowering the slider still wins.
 * Consequently adaptation silences noise up to twice the slider (the
 * capped exit level); anything louder keeps voicing and goes to the
 * server, whose VAD is the authority there. Mutable and volatile: the
 * hands-free screen retunes a take in flight.
 */
class SpeechActivity(
    /** Minimum RMS voice threshold (0-1): at/above the effective threshold = voice. */
    @Volatile var minRms: Float,
) {

    /** Ambient level estimate — asymmetric tracker over every frame's RMS. */
    var floor = 0f
        private set

    /** The last frame's decision — the hysteresis state. */
    var voiced = false
        private set

    /** Effective voice-open threshold: the slider, raised by the room's noise. */
    val enterRms: Float
        get() = (floor * FLOOR_FACTOR).coerceIn(minRms, minRms * ENTER_CAP)

    /** Voice-close threshold: a frame under this ends the voice run. */
    val exitRms: Float get() = enterRms * EXIT_RATIO

    /** One 40 ms frame: updates the floor estimate and returns the voice decision. */
    fun onFrame(rms: Float): Boolean {
        val enter = enterRms
        // The floor follows downward quickly (inter-word gaps are ambient)
        // and upward slowly (sustained loudness adapts, speech dips don't).
        floor += (rms - floor) * (if (rms < floor) FLOOR_DOWN else FLOOR_UP)
        voiced = if (voiced) rms >= enter * EXIT_RATIO else rms >= enter
        return voiced
    }

    private companion object {
        /** Voice must clear this multiple of the noise floor. */
        const val FLOOR_FACTOR = 3f
        /** The enter threshold never exceeds minRms * this. */
        const val ENTER_CAP = 4f
        /** Voice closes at enter * this (hysteresis band). */
        const val EXIT_RATIO = 0.5f
        /** Floor EMA step upward — ~1.6 s at the 40 ms frame cadence. */
        const val FLOOR_UP = 0.02f
        /** Floor EMA step downward — ~160 ms, so gaps reset it to ambient. */
        const val FLOOR_DOWN = 0.3f
    }
}
