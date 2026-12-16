package com.bluesmart.recorder.ui.sms

import android.app.Application
import android.content.Context
import android.content.SharedPreferences
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.sms.SimSubscription
import com.bluesmart.recorder.sms.SmsHub
import com.bluesmart.recorder.sms.SmsPrefs
import com.bluesmart.recorder.sms.SmsSim
import com.bluesmart.recorder.stt.EngineKind
import com.bluesmart.recorder.stt.LanguageCatalog
import com.bluesmart.recorder.stt.LanguageInfo
import com.bluesmart.recorder.stt.SourceKind
import com.bluesmart.recorder.stt.SttHub
import com.bluesmart.recorder.stt.SttPrefs
import com.bluesmart.recorder.tts.TtsController
import com.bluesmart.recorder.tts.TtsPrefs
import com.bluesmart.recorder.tts.VoiceInfo
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import java.util.Locale

/** The SMS settings surface — shared by the SMS settings screen and the SMS view's quick settings. */
data class SmsSettingsState(
    val serverNumber: String = "",
    val verbosity: String = SmsPrefs.VERBOSITY_LAST,
    val sttEngine: EngineKind = EngineKind.ANDROID_ON_DEVICE,
    /** The picked language tags in pick order — the first is the take's primary language. */
    val languages: List<String> = emptyList(),
    /** What the chosen engine offers — feeds the language chips; loaded async per engine. */
    val languageOptions: List<LanguageInfo> = emptyList(),
    val languagesLoading: Boolean = false,
    /** The engine can detect among several languages; when false only the first pick is used. */
    val supportsLanguageDetection: Boolean = true,
    val source: SourceKind = SourceKind.PHONE_MIC,
    /** READ_PHONE_STATE held — the sending-SIM control can list subscriptions. */
    val phonePermission: Boolean = false,
    /** Active subscriptions; the sending-SIM dropdown only shows for ≥2. */
    val sims: List<SimSubscription> = emptyList(),
    /** The effective outbound subscription — [SmsSim.DEFAULT_SUBSCRIPTION_ID] = platform default. */
    val simSelection: Int = SmsSim.DEFAULT_SUBSCRIPTION_ID,
    /** Quick toggles the SMS bar shows — decoupled from the Blue bar's own set. */
    val bottomButtons: Set<BottomBarButton> = SmsPrefs.DEFAULT_BOTTOM_BUTTONS,
    /** ISO 639-1 the replies are read aloud in — "" = Auto. */
    val ttsLanguage: String = "",
    /** Languages with at least one usable voice installed — the picker's choices. */
    val speechLanguages: List<Locale> = emptyList(),
)

class SmsSettingsViewModel(app: Application) : AndroidViewModel(app) {

    private val context get() = getApplication<Application>()
    private val prefs = SmsPrefs(app)
    private val sttPrefs = SttPrefs(app)
    private val ttsPrefs = TtsPrefs(app)
    private val hub = SmsHub.get(app)
    private val sttHub = SttHub.get(app)

    /** Per-engine offer cache for the language chips. */
    private val catalog = LanguageCatalog { kind -> sttHub.engine(kind).languages(sttPrefs.options(kind)) }
    private var languageJob: Job? = null
    private val sharedPrefs = context.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)

    /** The configured engine's voice list — feeds the speech-language picker. */
    private val tts = TtsController(app, viewModelScope)

    private val _state = MutableStateFlow(load())
    val state: StateFlow<SmsSettingsState> = _state.asStateFlow()

    /** A pick on the chat screen's composer chip lands here too — same pref. */
    private val prefsListener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
        when (key) {
            SmsPrefs.KEY_SUBSCRIPTION_ID -> refreshSims()
            SmsPrefs.KEY_BOTTOM_BUTTONS ->
                _state.update { it.copy(bottomButtons = prefs.bottomButtons) }
            SmsPrefs.KEY_TTS_LANGUAGE ->
                _state.update { it.copy(ttsLanguage = prefs.ttsLanguage) }
        }
    }

    init {
        sharedPrefs.registerOnSharedPreferenceChangeListener(prefsListener)
        tts.init(ttsPrefs.engine)
        viewModelScope.launch {
            tts.state.collect { engine ->
                _state.update { it.copy(speechLanguages = speechLanguages(engine.voices)) }
            }
        }
    }

    override fun onCleared() {
        sharedPrefs.unregisterOnSharedPreferenceChangeListener(prefsListener)
        tts.shutdown()
        super.onCleared()
    }

    private fun load(): SmsSettingsState {
        val sims = SmsSim.activeSubscriptions(context)
        return SmsSettingsState(
            serverNumber = prefs.serverNumber,
            verbosity = prefs.verbosity,
            sttEngine = prefs.sttEngine,
            languages = sttPrefs.languages(prefs.sttEngine),
            languageOptions = catalog.peek(prefs.sttEngine).orEmpty(),
            languagesLoading = catalog.peek(prefs.sttEngine) == null,
            supportsLanguageDetection = sttHub.engine(prefs.sttEngine).supportsLanguageDetection(),
            source = sttPrefs.source(prefs.sttEngine),
            phonePermission = SmsSim.hasPhoneState(context),
            sims = sims,
            simSelection = SmsSim.resolve(
                prefs.subscriptionId,
                sims.map(SimSubscription::subscriptionId),
            ),
            bottomButtons = prefs.bottomButtons,
            ttsLanguage = prefs.ttsLanguage,
        )
    }

    fun setServerNumber(number: String) {
        prefs.serverNumber = number
        _state.update { it.copy(serverNumber = number) }
    }

    /**
     * all-vs-last spoken replies — rides the next `__hdr v=…`; a change
     * always marks the field dirty so it reaches the client even when the
     * new value is the wire default.
     */
    fun setVerbosity(verbosity: String) {
        if (verbosity == prefs.verbosity) return
        prefs.verbosity = verbosity
        prefs.markDirty("v")
        _state.update { it.copy(verbosity = verbosity) }
    }

    fun setEngine(kind: EngineKind) {
        prefs.sttEngine = kind
        _state.update {
            it.copy(
                sttEngine = kind,
                languages = sttPrefs.languages(kind),
                languageOptions = catalog.peek(kind).orEmpty(),
                supportsLanguageDetection = sttHub.engine(kind).supportsLanguageDetection(),
                source = sttPrefs.source(kind),
            )
        }
    }

    /** A chip tap: toggles the tag in the pick — tap order holds, so the first pick stays primary. */
    fun toggleLanguage(tag: String) =
        setSelectedLanguages(toggleTag(_state.value.languages, tag))

    /** The manual entry: comma/space-separated tags appended to the pick. */
    fun addLanguages(text: String) {
        val tags = text.split(',', ' ', '\n').map { it.trim() }.filter { it.isNotEmpty() }
        setSelectedLanguages(_state.value.languages + tags.filter { it !in _state.value.languages })
    }

    private fun setSelectedLanguages(tags: List<String>) {
        sttPrefs.setLanguages(_state.value.sttEngine, tags)
        _state.update { it.copy(languages = tags) }
    }

    /** Loads the current engine's offer into the chips — on section open and engine switch. */
    fun loadLanguageOptions() {
        val kind = _state.value.sttEngine
        catalog.peek(kind)?.let { cached ->
            _state.update { it.copy(languageOptions = cached, languagesLoading = false) }
            return
        }
        languageJob?.cancel()
        languageJob = viewModelScope.launch {
            _state.update { it.copy(languagesLoading = true) }
            val langs = runCatching { catalog.options(kind) }.getOrElse { emptyList() }
            _state.update {
                if (it.sttEngine == kind) {
                    it.copy(languageOptions = langs, languagesLoading = false)
                } else {
                    it.copy(languagesLoading = false)
                }
            }
        }
    }

    fun setSource(source: SourceKind) {
        sttPrefs.setSource(_state.value.sttEngine, source)
        _state.update { it.copy(source = source) }
    }

    /**
     * Re-lists the active subscriptions and the permission flag — on
     * section resume and after the phone-permission request returns.
     */
    fun refreshSims() {
        val sims = SmsSim.activeSubscriptions(context)
        _state.update {
            it.copy(
                phonePermission = SmsSim.hasPhoneState(context),
                sims = sims,
                simSelection = SmsSim.resolve(
                    prefs.subscriptionId,
                    sims.map(SimSubscription::subscriptionId),
                ),
            )
        }
    }

    /**
     * The replies' read-aloud language — "" is Auto. Phone-local: it
     * never rides the `__hdr` line.
     */
    fun setTtsLanguage(language: String) {
        prefs.ttsLanguage = language
        _state.update { it.copy(ttsLanguage = prefs.ttsLanguage) }
    }

    /** The voice list belongs to the configured engine — re-init if the Voice screen changed it. */
    fun refreshVoices() {
        if (tts.state.value.engine != ttsPrefs.engine) tts.init(ttsPrefs.engine)
    }

    /** The settings' SIM pick: "Default SIM" and stale ids persist as the platform default. */
    fun setSim(subscriptionId: Int) {
        val resolved = SmsSim.select(
            prefs,
            subscriptionId,
            _state.value.sims.map(SimSubscription::subscriptionId),
        )
        _state.update { it.copy(simSelection = resolved) }
    }

    /** A quick toggle on or off the SMS bar — persisted independently of the Blue bar's set. */
    fun setBottomButton(button: BottomBarButton, shown: Boolean) {
        val buttons = _state.value.bottomButtons
        val next = if (shown) buttons + button else buttons - button
        prefs.bottomButtons = next
        _state.update { it.copy(bottomButtons = next) }
    }

    fun clearHistory() = hub.clearHistory()

    private companion object {
        /**
         * The languages a reply could actually be read in: one entry per
         * distinct voice language among the installed (usable) voices —
         * the same list `ReplySpeaker` picks from — sorted for display.
         */
        fun speechLanguages(voices: List<VoiceInfo>): List<Locale> =
            voices.filter { !it.notInstalled }
                .map { Locale(it.locale.language) }
                .distinct()
                .sortedBy { it.displayName }
    }
}
