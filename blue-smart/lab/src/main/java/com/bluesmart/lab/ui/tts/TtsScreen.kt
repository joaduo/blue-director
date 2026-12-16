package com.bluesmart.lab.ui.tts

import android.speech.tts.Voice
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Cloud
import androidx.compose.material.icons.outlined.PlayArrow
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LocalContentColor
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Slider
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.SpanStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.input.OffsetMapping
import androidx.compose.ui.text.input.TransformedText
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.tts.InitStatus
import com.bluesmart.recorder.tts.OutputUsage
import com.bluesmart.recorder.tts.VoiceInfo
import com.bluesmart.recorder.ui.components.Dropdown
import com.bluesmart.recorder.ui.components.SliderRow
import java.util.Locale

/** Screen for trying the device's TTS engines and voices. */
@Composable
fun TtsScreen(modifier: Modifier = Modifier, viewModel: TtsViewModel = viewModel()) {
    val state by viewModel.uiState.collectAsStateWithLifecycle()
    val tts = state.tts
    val ready = tts.initStatus == InitStatus.READY
    val canSpeak = ready && !state.recording && state.text.isNotBlank()

    LifecycleResumeEffect(Unit) {
        viewModel.onResume()
        onPauseOrDispose { }
    }

    LazyColumn(
        modifier = modifier.fillMaxSize(),
        verticalArrangement = Arrangement.spacedBy(8.dp),
        contentPadding = PaddingValues(16.dp),
    ) {
        item {
            OutlinedTextField(
                value = state.text,
                onValueChange = viewModel::setText,
                label = { Text("Text") },
                minLines = 3,
                visualTransformation = highlight(tts.spokenRange, MaterialTheme.colorScheme.tertiaryContainer),
                modifier = Modifier.fillMaxWidth(),
            )
        }
        item {
            Dropdown(
                label = "Engine",
                options = tts.engines,
                selected = tts.engines.firstOrNull { it.packageName == tts.engine },
                optionLabel = { it.label },
                onSelect = { viewModel.selectEngine(it.packageName) },
                enabled = tts.initStatus != InitStatus.INITIALIZING,
                modifier = Modifier.fillMaxWidth(),
            )
        }
        item {
            Dropdown(
                label = "Language",
                options = state.languages,
                selected = state.language,
                optionLabel = Locale::getDisplayName,
                onSelect = viewModel::selectLanguage,
                enabled = state.languages.isNotEmpty(),
                modifier = Modifier.fillMaxWidth(),
            )
        }
        item {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                FilterChip(
                    selected = state.localOnly,
                    onClick = { viewModel.setLocalOnly(!state.localOnly) },
                    label = { Text("Local only") },
                )
                FilterChip(
                    selected = state.hideNotInstalled,
                    onClick = { viewModel.setHideNotInstalled(!state.hideNotInstalled) },
                    label = { Text("Hide not installed") },
                )
            }
        }
        item {
            Text(
                "Voices (${state.voices.size}) — tap = select, ▶ = read now",
                style = MaterialTheme.typography.labelLarge,
            )
        }
        if (ready && state.voices.isEmpty()) {
            item { Text("No voices for this language / filters.") }
        }
        items(state.voices, key = { it.name }) { voice ->
            VoiceRow(
                voice = voice,
                selected = voice.name == state.selectedVoice?.name,
                playing = tts.speaking && tts.speakingVoice == voice.name,
                playEnabled = canSpeak,
                onSelect = { viewModel.selectVoice(voice) },
                onPlay = { viewModel.readWith(voice) },
            )
        }
        item { HorizontalDivider() }
        item {
            SliderRow("Rate", state.rate, viewModel::setRate, viewModel::saveRateAndPitch)
            SliderRow("Pitch", state.pitch, viewModel::setPitch, viewModel::saveRateAndPitch)
            TextButton(onClick = viewModel::resetRateAndPitch) { Text("Reset rate & pitch") }
        }
        item {
            Dropdown(
                label = "Output",
                options = OutputUsage.entries,
                selected = state.output,
                optionLabel = { it.label },
                onSelect = viewModel::selectOutput,
                modifier = Modifier.fillMaxWidth(),
            )
        }
        item {
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
                Button(onClick = viewModel::read, enabled = canSpeak, modifier = Modifier.weight(1f)) {
                    if (tts.speaking) {
                        CircularProgressIndicator(
                            strokeWidth = 2.dp,
                            color = LocalContentColor.current,
                            modifier = Modifier.size(18.dp),
                        )
                        Spacer(Modifier.width(8.dp))
                    }
                    Text("Read")
                }
                OutlinedButton(onClick = viewModel::stop, modifier = Modifier.weight(1f)) {
                    Text("Stop")
                }
            }
        }
        item { StatusLines(state) }
    }
}

@Composable
private fun StatusLines(state: TtsUiState) {
    val tts = state.tts
    val notes = buildList {
        add(
            "engine: " + when (tts.initStatus) {
                InitStatus.INITIALIZING -> "initializing…"
                InitStatus.READY -> "ready (${tts.engine})"
                InitStatus.FAILED -> "failed (${tts.engine ?: "default"})"
            }
        )
        tts.lastLatencyMs?.let { add("time to first audio: $it ms") }
        tts.lastError?.let { add("last error: $it") }
        if (state.recording) add("Read is disabled while recording (TTS would end up in the take).")
        if (state.callMode) add("Headset is in call mode: TTS plays over the call link (mono, call quality).")
    }
    Column {
        notes.forEach { Text(it, style = MaterialTheme.typography.bodySmall) }
    }
}

@Composable
private fun VoiceRow(
    voice: VoiceInfo,
    selected: Boolean,
    playing: Boolean,
    playEnabled: Boolean,
    onSelect: () -> Unit,
    onPlay: () -> Unit,
) {
    val background = if (selected) MaterialTheme.colorScheme.secondaryContainer else Color.Transparent
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier
            .fillMaxWidth()
            .background(background, RoundedCornerShape(8.dp))
            .clickable(onClick = onSelect)
            .padding(start = 8.dp),
    ) {
        Column(modifier = Modifier.weight(1f).padding(vertical = 6.dp)) {
            Text(voice.name, fontFamily = FontFamily.Monospace, fontSize = 13.sp)
            Row(
                horizontalArrangement = Arrangement.spacedBy(4.dp),
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Badge(qualityName(voice.quality))
                Badge("latency " + latencyName(voice.latency))
                if (voice.networkRequired) {
                    Icon(Icons.Outlined.Cloud, contentDescription = "Network", modifier = Modifier.size(16.dp))
                }
                if (voice.notInstalled) Badge("not installed", MaterialTheme.colorScheme.errorContainer)
            }
        }
        if (playing) {
            CircularProgressIndicator(strokeWidth = 2.dp, modifier = Modifier.padding(12.dp).size(24.dp))
        } else {
            IconButton(onClick = onPlay, enabled = playEnabled) {
                Icon(Icons.Outlined.PlayArrow, contentDescription = "Read with this voice")
            }
        }
    }
}

@Composable
private fun Badge(text: String, color: Color = MaterialTheme.colorScheme.surfaceVariant) {
    Text(
        text,
        fontSize = 11.sp,
        modifier = Modifier
            .background(color, RoundedCornerShape(4.dp))
            .padding(horizontal = 4.dp, vertical = 1.dp),
    )
}

/** Highlights the word being spoken without changing the editable text. */
private fun highlight(range: IntRange?, color: Color) = VisualTransformation { text ->
    if (range == null || range.first < 0 || range.last >= text.length) {
        TransformedText(text, OffsetMapping.Identity)
    } else {
        val styled = AnnotatedString.Builder(text).apply {
            addStyle(SpanStyle(background = color), range.first, range.last + 1)
        }.toAnnotatedString()
        TransformedText(styled, OffsetMapping.Identity)
    }
}

private fun qualityName(quality: Int) = when (quality) {
    Voice.QUALITY_VERY_LOW -> "VERY_LOW"
    Voice.QUALITY_LOW -> "LOW"
    Voice.QUALITY_NORMAL -> "NORMAL"
    Voice.QUALITY_HIGH -> "HIGH"
    Voice.QUALITY_VERY_HIGH -> "VERY_HIGH"
    else -> "Q$quality"
}

private fun latencyName(latency: Int) = when (latency) {
    Voice.LATENCY_VERY_LOW -> "VERY_LOW"
    Voice.LATENCY_LOW -> "LOW"
    Voice.LATENCY_NORMAL -> "NORMAL"
    Voice.LATENCY_HIGH -> "HIGH"
    Voice.LATENCY_VERY_HIGH -> "VERY_HIGH"
    else -> "L$latency"
}
