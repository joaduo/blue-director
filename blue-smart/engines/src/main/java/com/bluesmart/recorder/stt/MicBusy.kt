package com.bluesmart.recorder.stt

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * Mic ownership reported by the host app: BlueSmart sets this while its
 * recorder service is capturing, so live STT runs don't fight over the mic.
 * The lab app never sets it — nothing else there uses the mic.
 */
object MicBusy {
    private val _busy = MutableStateFlow(false)
    val busy: StateFlow<Boolean> = _busy.asStateFlow()

    fun set(value: Boolean) {
        _busy.value = value
    }
}
