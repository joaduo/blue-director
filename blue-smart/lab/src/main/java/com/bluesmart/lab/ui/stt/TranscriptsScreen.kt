package com.bluesmart.lab.ui.stt

import android.app.Application
import android.media.MediaPlayer
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Card
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewModelScope
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.stt.AttemptSummary
import com.bluesmart.recorder.stt.EngineKind
import com.bluesmart.recorder.stt.RunSpec
import com.bluesmart.recorder.stt.SourceKind
import com.bluesmart.lab.stt.SttAutomation
import com.bluesmart.recorder.stt.SttHub
import com.bluesmart.recorder.stt.SttPrefs
import com.bluesmart.recorder.stt.Transcript
import com.bluesmart.recorder.ui.components.Dropdown
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.distinctUntilChangedBy
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.File

data class TranscriptsUiState(
    val transcripts: List<Transcript> = emptyList(),
    val selected: String? = null,
    val busy: Boolean = false,
) {
    val current: Transcript? get() = transcripts.firstOrNull { it.sidecar.name == selected }
}

class TranscriptsViewModel(app: Application) : AndroidViewModel(app) {

    private val hub = SttHub.get(app)
    private val prefs = SttPrefs(app)
    private val _state = MutableStateFlow(TranscriptsUiState())
    val state: StateFlow<TranscriptsUiState> = _state.asStateFlow()
    private var player: MediaPlayer? = null

    init {
        // Reload whenever a run finishes.
        viewModelScope.launch {
            hub.state.distinctUntilChangedBy { it.lastAttempt }.collect { refresh() }
        }
        viewModelScope.launch {
            hub.state.collect { live -> _state.value = _state.value.copy(busy = live.busy) }
        }
    }

    fun select(sidecar: String?) {
        _state.value = _state.value.copy(selected = sidecar)
    }

    fun refresh() = viewModelScope.launch {
        val list = withContext(Dispatchers.IO) { hub.store.list() }
        _state.value = _state.value.copy(transcripts = list)
    }

    private fun audioOf(t: Transcript): File? =
        t.audioFile?.let { File(t.sidecar.parentFile, it) }?.takeIf { it.exists() }

    fun play(t: Transcript) {
        val wav = audioOf(t) ?: return
        player?.release()
        player = runCatching {
            MediaPlayer().apply { setDataSource(wav.absolutePath); prepare(); start() }
        }.getOrNull()
        EventLog.add("playing ${wav.name}")
    }

    fun run(t: Transcript, kind: EngineKind) {
        val wav = audioOf(t) ?: return
        val languages = prefs.languages(kind).ifEmpty { listOf(SttAutomation.defaultLanguage(kind)) }
        hub.launch(RunSpec(kind, SourceKind.RECORDING, languages, prefs.options(kind), wav))
    }

    fun shareIntent(t: Transcript) = shareFiles(getApplication(), listOfNotNull(audioOf(t), t.sidecar))

    override fun onCleared() {
        player?.release()
    }
}

/** Recordings with STT attempts; detail view compares attempts side by side. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun TranscriptsScreen(initialFile: String?, modifier: Modifier = Modifier, viewModel: TranscriptsViewModel = viewModel()) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    val context = LocalContext.current

    LifecycleResumeEffect(initialFile) {
        viewModel.refresh()
        if (initialFile != null && state.selected == null) viewModel.select(initialFile)
        onPauseOrDispose { }
    }
    BackHandler(enabled = state.selected != null) { viewModel.select(null) }

    val current = state.current
    LazyColumn(
        modifier = modifier.fillMaxSize(),
        contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        if (current == null) {
            if (state.transcripts.isEmpty()) {
                item { Text("No transcripts yet. Run an engine from one of the STT screens.") }
            }
            items(state.transcripts, key = { it.sidecar.name }) { t ->
                Card(Modifier.fillMaxWidth().clickable { viewModel.select(t.sidecar.name) }) {
                    Column(Modifier.padding(12.dp)) {
                        Text(t.audioFile ?: t.sidecar.name, style = MaterialTheme.typography.titleSmall)
                        Text(
                            "${t.attempts.size} attempt(s): " +
                                t.attempts.map { it.engine }.distinct().joinToString(", "),
                            style = MaterialTheme.typography.bodySmall,
                        )
                        t.attempts.lastOrNull { it.text.isNotBlank() }?.let {
                            Text("“${it.text.take(80)}”", fontSize = 13.sp)
                        }
                    }
                }
            }
        } else {
            item {
                Text(current.audioFile ?: current.sidecar.name, style = MaterialTheme.typography.titleMedium)
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    if (current.audioFile != null) OutlinedButton(onClick = { viewModel.play(current) }) { Text("Play") }
                    OutlinedButton(onClick = {
                        copyToClipboard(context, current.sidecar.readText())
                    }) { Text("Copy JSON") }
                    OutlinedButton(onClick = { context.startActivity(viewModel.shareIntent(current)) }) { Text("Share") }
                    OutlinedButton(onClick = { viewModel.select(null) }) { Text("Back") }
                }
                if (current.audioFile != null) {
                    Dropdown(
                        label = if (state.busy) "Run engine… (busy)" else "Run engine…",
                        options = EngineKind.entries,
                        selected = null,
                        optionLabel = { it.title },
                        onSelect = { viewModel.run(current, it) },
                        enabled = !state.busy,
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
            items(current.attempts.reversed(), key = { it.id }) { a -> AttemptCard(a) }
        }
    }
}

@Composable
private fun AttemptCard(a: AttemptSummary) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Row {
                Text("${a.id} · ${a.engine}", style = MaterialTheme.typography.titleSmall, modifier = Modifier.weight(1f))
                Text(a.languages.joinToString(","), style = MaterialTheme.typography.bodySmall)
            }
            Text(
                if (a.error != null) "error: ${a.error}" else a.text.ifBlank { "(no text)" },
                color = if (a.error != null) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.onSurface,
            )
            HorizontalDivider()
            Text(
                listOfNotNull(
                    a.mode, a.audio,
                    a.detectedLanguage?.let { "detected $it" },
                    a.topConfidence?.let { "conf %.2f".format(it) },
                    a.finalAfterEndMs?.let { "final−end ${it}ms" },
                    a.rtf?.let { "rtf %.2f".format(it) },
                    a.runId?.let { "run $it" },
                ).joinToString(" · "),
                fontFamily = FontFamily.Monospace, fontSize = 11.sp,
            )
        }
    }
}
