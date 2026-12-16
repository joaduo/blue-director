package com.bluesmart.lab.ui.stt

import android.app.Application
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.widget.Toast
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Mic
import androidx.compose.material.icons.outlined.Stop
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.stt.EngineKind
import com.bluesmart.recorder.stt.MlKitMode
import com.bluesmart.recorder.stt.Pace
import com.bluesmart.recorder.stt.RunPhase
import com.bluesmart.recorder.stt.SourceKind
import com.bluesmart.recorder.stt.SttOptions
import com.bluesmart.recorder.ui.components.Dropdown
import com.bluesmart.lab.ui.stt.components.DiagnosticsCard
import com.bluesmart.lab.ui.stt.components.LanguagePickerDialog
import com.bluesmart.lab.ui.stt.components.MetricsLine
import com.bluesmart.lab.ui.stt.components.SelectedLanguages
import com.bluesmart.recorder.ui.components.SwitchRow
import com.bluesmart.lab.ui.stt.components.languageLabel
import com.bluesmart.recorder.ui.theme.LocalRecorderColors
import kotlinx.coroutines.launch

/** Shared screen for one STT engine (Android Google / on-device, ML Kit). */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun SttEngineScreen(
    engine: EngineKind,
    onOpenTranscript: (String) -> Unit,
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    val viewModel: SttViewModel = viewModel(
        key = engine.id,
        factory = SttViewModel.factory(context.applicationContext as Application, engine),
    )
    val state by viewModel.uiState.collectAsStateWithLifecycle()
    val scope = rememberCoroutineScope()
    var pickerOpen by rememberSaveable { mutableStateOf(false) }
    val s = state.settings
    val o = s.options
    val live = state.live
    val colors = LocalRecorderColors.current

    LifecycleResumeEffect(Unit) {
        viewModel.onResume()
        onPauseOrDispose { }
    }

    if (pickerOpen) {
        LanguagePickerDialog(
            all = state.allLanguages,
            loading = state.languagesLoading,
            selected = s.languages,
            canDownload = engine != EngineKind.ANDROID_GOOGLE,
            onToggle = viewModel::toggleLanguage,
            onDownload = viewModel::download,
            onDismiss = { pickerOpen = false },
        )
    }

    LazyColumn(
        modifier = modifier.fillMaxSize(),
        contentPadding = PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item { DiagnosticsCard(state.diagnostics, viewModel::refreshDiagnostics) }

        item {
            SelectedLanguages(
                selected = s.languages,
                all = state.allLanguages,
                onRemove = viewModel::toggleLanguage,
                onEdit = { pickerOpen = true },
            )
        }

        item {
            Text("Source", style = MaterialTheme.typography.titleSmall)
            Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                SourceKind.entries.forEach { src ->
                    FilterChip(
                        selected = s.source == src,
                        onClick = { viewModel.setSource(src) },
                        label = { Text(src.label) },
                        enabled = src != SourceKind.HEADSET_MIC || state.headsetAvailable,
                    )
                }
            }
            if (s.source == SourceKind.RECORDING) {
                Dropdown(
                    label = "Recording",
                    options = state.recordings,
                    selected = s.file,
                    optionLabel = { it.name },
                    onSelect = viewModel::selectFile,
                    enabled = state.recordings.isNotEmpty(),
                    modifier = Modifier.fillMaxWidth(),
                )
            }
        }

        item { OptionsSection(engine, o, s.source) { viewModel.setOptions(it) } }

        item {
            val liveSource = s.source != SourceKind.RECORDING
            val blocked = liveSource && state.recorderBusy
            Column(horizontalAlignment = Alignment.CenterHorizontally, modifier = Modifier.fillMaxWidth()) {
                if (state.runningHere && live.phase != RunPhase.FINISHING) {
                    Button(
                        onClick = viewModel::stop,
                        colors = ButtonDefaults.buttonColors(containerColor = colors.recording),
                        modifier = Modifier.fillMaxWidth().height(56.dp),
                    ) {
                        Icon(Icons.Outlined.Stop, null)
                        Spacer(Modifier.width(8.dp))
                        Text(if (liveSource) "Stop" else "Stop feeding")
                    }
                } else {
                    Button(
                        onClick = viewModel::start,
                        enabled = !live.busy && !blocked && s.languages.isNotEmpty() &&
                            (liveSource || s.file != null),
                        modifier = Modifier.fillMaxWidth().height(56.dp),
                    ) {
                        if (live.busy) {
                            CircularProgressIndicator(strokeWidth = 2.dp, modifier = Modifier.size(18.dp))
                            Spacer(Modifier.width(8.dp))
                        } else {
                            Icon(Icons.Outlined.Mic, null)
                            Spacer(Modifier.width(8.dp))
                        }
                        Text(
                            when {
                                live.busy && !state.runningHere -> "Busy: ${live.spec?.engine?.title}"
                                live.phase == RunPhase.FINISHING -> "Finishing…"
                                liveSource -> "Start"
                                else -> "Transcribe"
                            }
                        )
                    }
                }
                if (blocked) Text("The recorder is using the mic.", style = MaterialTheme.typography.bodySmall)
                if (state.runningHere) {
                    LinearProgressIndicator(
                        progress = { ((live.levelDb + 60f) / 60f).coerceIn(0f, 1f) },
                        modifier = Modifier.fillMaxWidth().padding(top = 6.dp),
                    )
                }
                if (live.queued > 0) Text("${live.queued} run(s) queued", style = MaterialTheme.typography.bodySmall)
            }
        }

        if (state.showLast) {
            item { ResultCard(state) }
            item {
                val wav = live.lastWav
                FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    if (wav != null && !live.busy) {
                        OutlinedButton(onClick = viewModel::runOthers) { Text("Run on others") }
                    }
                    val sidecar = live.lastSidecar
                    if (sidecar != null) {
                        OutlinedButton(onClick = {
                            scope.launch {
                                viewModel.sidecarText()?.let { copyToClipboard(context, it) }
                            }
                        }) { Text("Copy JSON") }
                        OutlinedButton(onClick = {
                            viewModel.shareIntent()?.let(context::startActivity)
                        }) { Text("Share") }
                        OutlinedButton(onClick = { onOpenTranscript(sidecar.name) }) {
                            Text("Transcripts")
                        }
                    }
                }
            }
        }

        if (live.messages.isNotEmpty()) {
            item {
                Column {
                    live.messages.takeLast(5).forEach {
                        Text(it, style = MaterialTheme.typography.bodySmall)
                    }
                }
            }
        }
    }
}

@Composable
private fun OptionsSection(engine: EngineKind, o: SttOptions, source: SourceKind, onChange: (SttOptions) -> Unit) {
    var expanded by rememberSaveable { mutableStateOf(false) }
    Column {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text("Options", style = MaterialTheme.typography.titleSmall, modifier = Modifier.weight(1f))
            TextButton(onClick = { expanded = !expanded }) { Text(if (expanded) "Hide" else "Show") }
        }
        if (!expanded) return@Column
        val android = engine != EngineKind.MLKIT
        val fromFile = source == SourceKind.RECORDING
        if (android) {
            SwitchRow("Partial results", o.partials) { onChange(o.copy(partials = it)) }
            Dropdown(
                label = "Max alternatives",
                options = (1..5).toList(),
                selected = o.maxResults,
                optionLabel = { it.toString() },
                onSelect = { onChange(o.copy(maxResults = it)) },
                modifier = Modifier.fillMaxWidth(),
            )
            if (engine == EngineKind.ANDROID_GOOGLE) {
                SwitchRow("Prefer offline", o.preferOffline) { onChange(o.copy(preferOffline = it)) }
            }
            SwitchRow("Segmented session (until audio ends)", o.segmented) { onChange(o.copy(segmented = it)) }
            SwitchRow("Language detection (2+ languages, API 34+)", o.languageDetection) {
                onChange(o.copy(languageDetection = it))
            }
            SwitchRow("Language switch mid-utterance", o.languageSwitch, enabled = o.languageDetection) {
                onChange(o.copy(languageSwitch = it))
            }
            Dropdown(
                label = "End-of-speech silence",
                options = listOf<Int?>(null, 500, 1000, 1500, 2000, 3000),
                selected = o.silenceMs,
                optionLabel = { it?.let { ms -> "$ms ms" } ?: "engine default" },
                onSelect = { onChange(o.copy(silenceMs = it)) },
                modifier = Modifier.fillMaxWidth(),
            )
        } else {
            Dropdown(
                label = "ML Kit mode",
                options = MlKitMode.entries,
                selected = o.mlKitMode,
                optionLabel = { it.id },
                onSelect = { onChange(o.copy(mlKitMode = it)) },
                modifier = Modifier.fillMaxWidth(),
            )
            SwitchRow("Recording as one-shot file (no word timing)", o.mlKitOneShot, enabled = fromFile) {
                onChange(o.copy(mlKitOneShot = it))
            }
        }
        SwitchRow("Word timing", o.wordTiming) { onChange(o.copy(wordTiming = it)) }
        if (fromFile && android) {
            SwitchRow("Feed recording in real time", o.pace == Pace.REALTIME) {
                onChange(o.copy(pace = if (it) Pace.REALTIME else Pace.FAST))
            }
        }
        if (!fromFile) {
            SwitchRow("Engine opens the mic itself (no WAV saved)", o.engineMic) { onChange(o.copy(engineMic = it)) }
        }
    }
}

@Composable
private fun ResultCard(state: SttUiState) {
    val live = state.live
    val attempt = live.lastAttempt?.takeIf { !live.busy && it.engine == state.engine }
    Card(modifier = Modifier.fillMaxWidth()) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
            val text = live.segments.mapNotNull { it.alternatives.firstOrNull()?.text?.trim()?.takeIf(String::isNotEmpty) }
                .joinToString(" ")
            if (text.isNotEmpty()) Text(text, style = MaterialTheme.typography.bodyLarge)
            if (live.partial.isNotEmpty()) {
                Text(live.partial, fontStyle = FontStyle.Italic, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            if (text.isEmpty() && live.partial.isEmpty()) {
                Text(
                    if (live.busy) "listening…" else "(no text)",
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            live.detectedLanguage?.let { Text("detected: ${languageLabel(it)}", style = MaterialTheme.typography.bodySmall) }
            live.error?.let {
                Text("error: ${it.code}${it.message?.let { m -> " — $m" } ?: ""}", color = MaterialTheme.colorScheme.error)
            }
            attempt?.alternatives?.takeIf { it.size > 1 || it.firstOrNull()?.confidence != null }?.let { alts ->
                HorizontalDivider()
                Text("Alternatives", style = MaterialTheme.typography.labelMedium)
                alts.forEach { alt ->
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(alt.text, modifier = Modifier.weight(1f), fontSize = 13.sp)
                        alt.confidence?.let {
                            LinearProgressIndicator(progress = { it }, modifier = Modifier.width(60.dp))
                            Text(" %.2f".format(it), fontSize = 12.sp)
                        }
                    }
                }
            }
            val words = live.segments.flatMap { it.words }
            if (words.isNotEmpty()) {
                Text(
                    words.joinToString("  ") { "${it.text}@${it.startMs}" },
                    fontFamily = FontFamily.Monospace, fontSize = 11.sp,
                )
            }
            MetricsLine(live.metrics, fromFile = live.spec?.source == SourceKind.RECORDING)
            attempt?.let {
                Text(
                    "${it.engineDetail} · ${it.audioPath.id} · ${it.languages.joinToString(",")}",
                    style = MaterialTheme.typography.bodySmall,
                )
            }
        }
    }
}

fun copyToClipboard(context: Context, text: String) {
    context.getSystemService(ClipboardManager::class.java)
        .setPrimaryClip(ClipData.newPlainText("STT JSON", text))
    Toast.makeText(context, "JSON copied", Toast.LENGTH_SHORT).show()
}
