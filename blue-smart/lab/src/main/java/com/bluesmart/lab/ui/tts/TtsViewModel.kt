package com.bluesmart.lab.ui.tts

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.stt.MicBusy
import com.bluesmart.recorder.stt.SttHub
import com.bluesmart.recorder.tts.OutputUsage
import com.bluesmart.recorder.tts.TtsController
import com.bluesmart.recorder.tts.TtsPrefs
import com.bluesmart.recorder.tts.TtsState
import com.bluesmart.recorder.tts.VoiceInfo
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.flow.update
import java.util.Locale

/** User choices held by the ViewModel (survive navigation). */
private data class TtsSettings(
    /** Null until the user edits the text: the sample for the language is shown. */
    val editedText: String? = null,
    val language: Locale? = null,
    val voice: String? = null,
    val localOnly: Boolean = false,
    val hideNotInstalled: Boolean = false,
    val rate: Float = 1f,
    val pitch: Float = 1f,
    val output: OutputUsage = OutputUsage.ASSISTANT,
)

data class TtsUiState(
    val tts: TtsState = TtsState(),
    val text: String = "",
    val languages: List<Locale> = emptyList(),
    val language: Locale? = null,
    /** Voices of [language] after the filters. */
    val voices: List<VoiceInfo> = emptyList(),
    /** Voice used by Read: the selection, or the first voice of the language. */
    val selectedVoice: VoiceInfo? = null,
    val localOnly: Boolean = false,
    val hideNotInstalled: Boolean = false,
    val rate: Float = 1f,
    val pitch: Float = 1f,
    val output: OutputUsage = OutputUsage.ASSISTANT,
    val recording: Boolean = false,
    /** A Bluetooth call link is open (e.g. an STT headset run): TTS plays over it. */
    val callMode: Boolean = false,
)

class TtsViewModel(app: Application) : AndroidViewModel(app) {

    private val prefs = TtsPrefs(app)
    private val controller = TtsController(app, viewModelScope)
    private val settings = MutableStateFlow(
        TtsSettings(
            voice = prefs.voice,
            rate = prefs.rate,
            pitch = prefs.pitch,
            output = prefs.output,
        )
    )

    val uiState: StateFlow<TtsUiState> = combine(
        controller.state, settings, MicBusy.busy, SttHub.get(app).state
    ) { tts, s, micBusy, _ ->
        val languages = sortLanguages(tts.voices.map { it.locale }.distinct())
        val language = s.language?.takeIf { it in languages }
            ?: tts.voices.firstOrNull { it.name == s.voice }?.locale
            ?: pickDeviceLanguage(languages)
        val languageVoices = tts.voices.filter { it.locale == language }
        val voices = languageVoices.filter {
            (!s.localOnly || !it.networkRequired) && (!s.hideNotInstalled || !it.notInstalled)
        }
        TtsUiState(
            tts = tts,
            text = s.editedText ?: sampleText(language),
            languages = languages,
            language = language,
            voices = voices,
            selectedVoice = languageVoices.firstOrNull { it.name == s.voice } ?: voices.firstOrNull(),
            localOnly = s.localOnly,
            hideNotInstalled = s.hideNotInstalled,
            rate = s.rate,
            pitch = s.pitch,
            output = s.output,
            recording = micBusy,
            callMode = CallLink.active,
        )
    }.stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), TtsUiState())

    init {
        controller.init(prefs.engine)
    }

    fun onResume() = Unit

    fun setText(text: String) = settings.update { it.copy(editedText = text) }

    fun selectEngine(packageName: String) {
        if (packageName == controller.state.value.engine) return
        prefs.engine = packageName
        settings.update { it.copy(language = null) }
        controller.init(packageName)
    }

    fun selectLanguage(locale: Locale) = settings.update { it.copy(language = locale) }

    fun selectVoice(voice: VoiceInfo) {
        prefs.setVoiceFor(voice.locale.language, voice.name)
        settings.update { it.copy(voice = voice.name) }
    }

    fun setLocalOnly(enabled: Boolean) = settings.update { it.copy(localOnly = enabled) }

    fun setHideNotInstalled(enabled: Boolean) = settings.update { it.copy(hideNotInstalled = enabled) }

    fun setRate(rate: Float) = settings.update { it.copy(rate = rate) }

    fun setPitch(pitch: Float) = settings.update { it.copy(pitch = pitch) }

    /** Persists rate/pitch once a slider drag ends. */
    fun saveRateAndPitch() {
        prefs.rate = settings.value.rate
        prefs.pitch = settings.value.pitch
    }

    fun resetRateAndPitch() {
        settings.update { it.copy(rate = 1f, pitch = 1f) }
        saveRateAndPitch()
    }

    fun selectOutput(output: OutputUsage) {
        prefs.output = output
        settings.update { it.copy(output = output) }
    }

    /** Reads the text with the selected voice. */
    fun read() = speakWith(uiState.value.selectedVoice)

    /** ▶ on a row: reads the text with that voice right away (A/B comparison). */
    fun readWith(voice: VoiceInfo) = speakWith(voice)

    private fun speakWith(voice: VoiceInfo?) {
        val state = uiState.value
        if (state.recording) return // TTS would end up in the take through the phone mic
        controller.speak(state.text, voice, state.rate, state.pitch, state.output)
    }

    fun stop() = controller.stop()

    override fun onCleared() {
        controller.shutdown()
    }

    private companion object {
        /** Sorted by display name, with the device locale (or its language) first. */
        fun sortLanguages(locales: List<Locale>): List<Locale> {
            val device = Locale.getDefault()
            return locales.sortedWith(
                compareBy<Locale>(
                    { if (it == device) 0 else if (it.language == device.language) 1 else 2 },
                    { it.displayName },
                )
            )
        }

        fun pickDeviceLanguage(languages: List<Locale>): Locale? {
            val device = Locale.getDefault()
            return languages.firstOrNull { it == device }
                ?: languages.firstOrNull { it.language == device.language }
                ?: languages.firstOrNull()
        }

        fun sampleText(locale: Locale?): String = when (locale?.language) {
            "es" -> "Hola, esta es una prueba de voz. ¿Se entiende bien lo que digo? " +
                "Mañana a las nueve tengo una reunión con el equipo."
            "pt" -> "Olá, este é um teste de voz. Dá para entender bem o que eu digo? " +
                "Amanhã às nove tenho uma reunião com a equipe."
            "fr" -> "Bonjour, ceci est un test de voix. Est-ce que vous me comprenez bien ? " +
                "Demain à neuf heures, j'ai une réunion avec l'équipe."
            "de" -> "Hallo, das ist ein Sprachtest. Kann man gut verstehen, was ich sage? " +
                "Morgen um neun habe ich ein Treffen mit dem Team."
            "it" -> "Ciao, questa è una prova della voce. Si capisce bene quello che dico? " +
                "Domani alle nove ho una riunione con il team."
            else -> "Hello, this is a voice test. Can you clearly understand what I'm saying? " +
                "Tomorrow at nine I have a meeting with the team."
        }
    }
}
