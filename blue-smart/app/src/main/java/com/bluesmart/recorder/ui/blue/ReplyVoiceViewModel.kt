package com.bluesmart.recorder.ui.blue

import android.app.Application
import android.content.Context
import android.content.SharedPreferences
import androidx.lifecycle.AndroidViewModel
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.catchUpMinutes
import com.bluesmart.recorder.blue.speakAutomated
import com.bluesmart.recorder.blue.speakLastOnly
import com.bluesmart.recorder.blue.speakReplies
import com.bluesmart.recorder.blue.speakSent
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update

data class ReplyVoicePrefs(
    val speakReplies: Boolean = true,
    val speakLastOnly: Boolean = true,
    val speakAutomated: Boolean = true,
    val speakSent: Boolean = true,
    val catchUpMinutes: Int = BluePrefs.DEFAULT_CATCH_UP_MINUTES,
)

/** When blue mode speaks; the voice itself lives in [TtsViewModel]. */
class ReplyVoiceViewModel(app: Application) : AndroidViewModel(app) {
    private val prefs = BluePrefs(app)

    private fun current() = ReplyVoicePrefs(
        prefs.speakReplies,
        prefs.speakLastOnly,
        prefs.speakAutomated,
        prefs.speakSent,
        prefs.catchUpMinutes,
    )

    private val _state = MutableStateFlow(current())
    val state: StateFlow<ReplyVoicePrefs> = _state.asStateFlow()

    /** Another screen's instance may write the same prefs (Voice screen vs quick settings). */
    private val sharedPrefs = app.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)
    private val prefsListener = SharedPreferences.OnSharedPreferenceChangeListener { _, _ ->
        _state.value = current()
    }

    init {
        sharedPrefs.registerOnSharedPreferenceChangeListener(prefsListener)
    }

    override fun onCleared() {
        sharedPrefs.unregisterOnSharedPreferenceChangeListener(prefsListener)
        super.onCleared()
    }

    fun setSpeakReplies(on: Boolean) {
        prefs.speakReplies = on
        _state.update { it.copy(speakReplies = on) }
    }

    fun setSpeakLastOnly(on: Boolean) {
        prefs.speakLastOnly = on
        _state.update { it.copy(speakLastOnly = on) }
    }

    fun setSpeakAutomated(on: Boolean) {
        prefs.speakAutomated = on
        _state.update { it.copy(speakAutomated = on) }
    }

    fun setSpeakSent(on: Boolean) {
        prefs.speakSent = on
        _state.update { it.copy(speakSent = on) }
    }

    fun setCatchUpMinutes(minutes: Int) {
        prefs.catchUpMinutes = minutes
        _state.update { it.copy(catchUpMinutes = minutes) }
    }
}
