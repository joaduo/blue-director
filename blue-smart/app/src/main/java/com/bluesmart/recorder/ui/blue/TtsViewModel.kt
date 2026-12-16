package com.bluesmart.recorder.ui.blue

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.service.ServiceStatus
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
    val language: Locale? = null,
    /** Legacy global pick — the fallback until it migrates into [voices]. */
    val voice: String? = null,
    /** Per-language picks (ISO 639-1 → voice name); a missing entry reads Automatic. */
    val voices: Map<String, String> = emptyMap(),
    val localOnly: Boolean = false,
    val hideNotInstalled: Boolean = false,
    val rate: Float = 1f,
    val pitch: Float = 1f,
    val output: OutputUsage = OutputUsage.ASSISTANT,
    val keepCallMode: Boolean = false,
)

data class TtsUiState(
    val tts: TtsState = TtsState(),
    val text: String = "",
    val languages: List<Locale> = emptyList(),
    val language: Locale? = null,
    /** Voices of [language] after the filters. */
    val voices: List<VoiceInfo> = emptyList(),
    /** The pick for [language] — null reads Automatic (offline-first match). */
    val selectedVoice: VoiceInfo? = null,
    val localOnly: Boolean = false,
    val hideNotInstalled: Boolean = false,
    val rate: Float = 1f,
    val pitch: Float = 1f,
    val output: OutputUsage = OutputUsage.ASSISTANT,
    val recording: Boolean = false,
    /** Service armed with "keep headset in call mode": TTS goes over the call link. */
    val callMode: Boolean = false,
)

class TtsViewModel(app: Application) : AndroidViewModel(app) {

    private val prefs = TtsPrefs(app)
    private val controller = TtsController(app, viewModelScope)
    private val settings = MutableStateFlow(
        TtsSettings(
            voice = prefs.voice,
            voices = prefs.voices,
            rate = prefs.rate,
            pitch = prefs.pitch,
            output = prefs.output,
            keepCallMode = MicPicker.keepCallMode(app),
        )
    )

    val uiState: StateFlow<TtsUiState> = combine(
        controller.state, settings, ServiceStatus.state
    ) { tts, s, recorder ->
        val languages = sortLanguages(tts.voices.map { it.locale }.distinct())
        val language = s.language?.takeIf { it in languages }
            ?: tts.voices.firstOrNull { it.name == s.voice }?.locale
            ?: pickDeviceLanguage(languages)
        val languageVoices = tts.voices.filter { it.locale == language }
        val voices = languageVoices.filter {
            (!s.localOnly || !it.networkRequired) && (!s.hideNotInstalled || !it.notInstalled)
        }
        // This language's pick (its map entry, or the unmigrated legacy
        // pick); null in the UI reads Automatic.
        val mapped = language?.language?.let(s.voices::get) ?: s.voice
        TtsUiState(
            tts = tts,
            text = sampleText(language),
            languages = languages,
            language = language,
            voices = voices,
            selectedVoice = languageVoices.firstOrNull { it.name == mapped },
            localOnly = s.localOnly,
            hideNotInstalled = s.hideNotInstalled,
            rate = s.rate,
            pitch = s.pitch,
            output = s.output,
            recording = recorder.recording,
            callMode = CallLink.active || (recorder.running && s.keepCallMode),
        )
    }.stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), TtsUiState())

    init {
        controller.init(prefs.engine)
    }

    /**
     * The Audio screen may have changed "keep call mode" meanwhile, and the
     * Voice screen and quick settings each hold their own instance — pick up
     * whatever the other one persisted.
     */
    fun onResume() {
        settings.update {
            it.copy(
                keepCallMode = MicPicker.keepCallMode(getApplication()),
                voice = prefs.voice,
                voices = prefs.voices,
                rate = prefs.rate,
                pitch = prefs.pitch,
                output = prefs.output,
            )
        }
        prefs.engine?.let { saved ->
            if (saved != controller.state.value.engine) {
                settings.update { it.copy(language = null) }
                controller.init(saved)
            }
        }
    }

    fun selectEngine(packageName: String) {
        if (packageName == controller.state.value.engine) return
        prefs.engine = packageName
        settings.update { it.copy(language = null) }
        controller.init(packageName)
    }

    fun selectLanguage(locale: Locale) = settings.update { it.copy(language = locale) }

    /** [voice] becomes the pick for the current language — null resets
     * it to Automatic. */
    fun selectVoice(voice: VoiceInfo?) {
        val lang = uiState.value.language?.language ?: return
        prefs.setVoiceFor(lang, voice?.name)
        settings.update { it.copy(voices = prefs.voices, voice = prefs.voice) }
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

    /** Reads the sample text with the selected voice — Automatic lets
     * the engine match the language. */
    fun read() {
        val state = uiState.value
        if (state.recording) return // TTS would end up in the take through the phone mic
        val output = OutputUsage.resolve(state.output, CallLink.active)
        controller.speak(
            state.text, state.selectedVoice, state.rate, state.pitch, output,
            state.language?.language,
        )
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
