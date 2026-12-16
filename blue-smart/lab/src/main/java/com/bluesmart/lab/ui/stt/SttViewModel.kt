package com.bluesmart.lab.ui.stt

import android.app.Application
import android.content.Intent
import android.media.AudioManager
import androidx.core.content.FileProvider
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.initializer
import androidx.lifecycle.viewmodel.viewModelFactory
import com.bluesmart.recorder.audio.MicPicker
import com.bluesmart.recorder.recordings.Recordings
import com.bluesmart.recorder.stt.MicBusy
import com.bluesmart.recorder.stt.EngineKind
import com.bluesmart.recorder.stt.LanguageInfo
import com.bluesmart.recorder.stt.RunSpec
import com.bluesmart.recorder.stt.SourceKind
import com.bluesmart.lab.stt.SttAutomation
import com.bluesmart.recorder.stt.SttHub
import com.bluesmart.recorder.stt.SttLiveState
import com.bluesmart.recorder.stt.SttOptions
import com.bluesmart.recorder.stt.SttPrefs
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.combine
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File
import java.util.Locale

/** Screen-local choices for one engine screen. */
data class SttSettings(
    val languages: List<String> = emptyList(),
    val options: SttOptions = SttOptions(),
    val source: SourceKind = SourceKind.PHONE_MIC,
    val file: File? = null,
)

data class SttUiState(
    val engine: EngineKind,
    val settings: SttSettings = SttSettings(),
    val live: SttLiveState = SttLiveState(),
    val diagnostics: Map<String, Any?>? = null,
    val allLanguages: List<LanguageInfo> = emptyList(),
    val languagesLoading: Boolean = false,
    val recordings: List<File> = emptyList(),
    val headsetAvailable: Boolean = false,
    val recorderBusy: Boolean = false,
) {
    /** The hub is running something for this screen's engine. */
    val runningHere: Boolean get() = live.busy && live.spec?.engine == engine
    /** The last attempt shown on this screen belongs to this engine. */
    val showLast: Boolean get() = live.spec?.engine == engine
}

class SttViewModel(app: Application, private val kind: EngineKind) : AndroidViewModel(app) {

    private val hub = SttHub.get(app)
    private val prefs = SttPrefs(app)
    private val settings = MutableStateFlow(
        SttSettings(
            languages = prefs.languages(kind).ifEmpty { listOf(SttAutomation.defaultLanguage(kind)) },
            options = prefs.options(kind),
            source = prefs.source(kind),
        )
    )
    private val extras = MutableStateFlow(SttUiState(kind))

    val uiState: StateFlow<SttUiState> = combine(extras, settings, hub.state, MicBusy.busy) { e, s, live, micBusy ->
        e.copy(settings = s, live = live, recorderBusy = micBusy)
    }.stateIn(viewModelScope, SharingStarted.WhileSubscribed(5_000), SttUiState(kind))

    init {
        refreshDiagnostics()
        loadLanguages()
    }

    fun onResume() {
        val dir = Recordings.dir(getApplication())
        val wavs = dir.listFiles { f -> f.extension.equals("wav", true) }
            ?.sortedByDescending { it.lastModified() }.orEmpty()
        val inputs = getApplication<Application>().getSystemService(AudioManager::class.java)
            .getDevices(AudioManager.GET_DEVICES_INPUTS)
        extras.update { it.copy(recordings = wavs, headsetAvailable = inputs.any { d -> MicPicker.isBluetoothMic(d) }) }
        if (settings.value.file == null || settings.value.file?.exists() == false) {
            settings.update { it.copy(file = wavs.firstOrNull()) }
        }
    }

    fun refreshDiagnostics() = viewModelScope.launch {
        extras.update { it.copy(diagnostics = null) }
        val d = runCatching { hub.engine(kind).diagnostics() }.getOrElse { mapOf("error" to it.message) }
        extras.update { it.copy(diagnostics = d) }
    }

    fun loadLanguages() = viewModelScope.launch {
        extras.update { it.copy(languagesLoading = true) }
        val langs = runCatching { hub.engine(kind).languages(settings.value.options) }.getOrElse { emptyList() }
        extras.update { it.copy(allLanguages = sortLanguages(langs), languagesLoading = false) }
    }

    fun toggleLanguage(tag: String) = updateSettings {
        val next = if (tag in it.languages) it.languages - tag else it.languages + tag
        it.copy(languages = next)
    }

    fun setLanguages(tags: List<String>) = updateSettings { it.copy(languages = tags) }

    fun setOptions(options: SttOptions) {
        val modeChanged = options.mlKitMode != settings.value.options.mlKitMode
        updateSettings { it.copy(options = options) }
        if (modeChanged) loadLanguages()
    }

    fun setSource(source: SourceKind) = updateSettings { it.copy(source = source) }

    fun selectFile(file: File) = settings.update { it.copy(file = file) }

    private fun updateSettings(transform: (SttSettings) -> SttSettings) {
        settings.update(transform)
        val s = settings.value
        prefs.setLanguages(kind, s.languages)
        prefs.setOptions(kind, s.options)
        prefs.setSource(kind, s.source)
    }

    fun start() {
        val s = settings.value
        if (s.languages.isEmpty()) return
        hub.launch(RunSpec(kind, s.source, s.languages, s.options, s.file)) { onResume() }
    }

    fun stop() = hub.stop()

    fun runOthers() {
        val wav = uiState.value.live.lastWav ?: return
        val s = settings.value
        hub.launchOthers(wav, except = kind, languages = s.languages, options = s.options)
    }

    fun download(tags: List<String>) {
        hub.download(kind, tags, settings.value.options)
    }

    suspend fun sidecarText(): String? = withContext(Dispatchers.IO) {
        uiState.value.live.lastSidecar?.takeIf { it.exists() }?.readText()
    }

    fun shareIntent(): Intent? {
        val live = uiState.value.live
        val files = listOfNotNull(live.lastWav, live.lastSidecar).filter { it.exists() }
        if (files.isEmpty()) return null
        return shareFiles(getApplication(), files)
    }

    companion object {
        fun factory(app: Application, kind: EngineKind) = viewModelFactory {
            initializer { SttViewModel(app, kind) }
        }

        /** Device locale (and its language) first, then by display name. */
        fun sortLanguages(langs: List<LanguageInfo>): List<LanguageInfo> {
            val device = Locale.getDefault()
            return langs.sortedWith(compareBy<LanguageInfo>(
                {
                    val l = Locale.forLanguageTag(it.tag)
                    if (l == device) 0 else if (l.language == device.language) 1 else 2
                },
                { Locale.forLanguageTag(it.tag).displayName },
            ))
        }
    }
}

/** ACTION_SEND(_MULTIPLE) for recordings and sidecars through the FileProvider. */
fun shareFiles(app: Application, files: List<File>): Intent {
    val uris = ArrayList(files.map {
        FileProvider.getUriForFile(app, "${app.packageName}.fileprovider", it)
    })
    val intent = if (uris.size == 1) {
        Intent(Intent.ACTION_SEND).putExtra(Intent.EXTRA_STREAM, uris[0])
    } else {
        Intent(Intent.ACTION_SEND_MULTIPLE).putParcelableArrayListExtra(Intent.EXTRA_STREAM, uris)
    }
    return Intent.createChooser(intent.setType("*/*").addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION), null)
}
