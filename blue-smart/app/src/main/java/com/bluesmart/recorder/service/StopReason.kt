package com.bluesmart.recorder.service

/**
 * Why a take ends — two decisions in one: what to do with the audio, and
 * what the stop means for the hands-free loop.
 */
internal enum class StopReason {
    /** Stop and send/save (toggle, watch stop, take limit, service destroy). */
    SEND,
    /** The take's VAD heard no speech — discard it and count a silent take. */
    DISCARD_SILENT,
    /** The user discarded the take — "stop listening for now", pauses the loop. */
    DISCARD_USER,
}
