package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.PlayArrow
import androidx.compose.material.icons.outlined.RestartAlt
import androidx.compose.material.icons.outlined.Stop
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.tts.InitStatus
import com.bluesmart.recorder.tts.OutputUsage
import com.bluesmart.recorder.tts.VoiceInfo
import com.bluesmart.recorder.ui.components.Dropdown
import com.bluesmart.recorder.ui.components.SliderRow
import com.bluesmart.recorder.ui.components.SwitchRow
import com.bluesmart.recorder.ui.components.Tip
import java.util.Locale

/**
 * The shared bodies of the Voice screen's sections — the screen wraps each
 * in a collapsible card, the Blue view's quick settings renders the pinned
 * ones expanded. Each body reads its own view models, so either host just
 * names the section. Sections of other screens render nothing here.
 */
@Composable
fun VoiceSectionBody(
    section: QuickSection,
    tts: TtsViewModel = viewModel(),
    voice: ReplyVoiceViewModel = viewModel(),
) {
    when (section) {
        QuickSection.REPLIES -> RepliesSection(voice)
        QuickSection.VOICE -> VoicePickSection(tts)
        QuickSection.PLAYBACK -> PlaybackSection(tts)
        else -> Unit
    }
}

/** When blue mode speaks: own replies, automated ones, the "Sent" ack and the catch-up limit. */
@Composable
private fun RepliesSection(voice: ReplyVoiceViewModel) {
    val prefs by voice.state.collectAsStateWithLifecycle()
    SwitchRow("Speak replies to my takes", prefs.speakReplies, onChange = voice::setSpeakReplies)
    SwitchRow("Only read the last message of each turn", prefs.speakLastOnly, onChange = voice::setSpeakLastOnly)
    SwitchRow("Speak automated replies (e.g. an agent finished)", prefs.speakAutomated, onChange = voice::setSpeakAutomated)
    SwitchRow("Say \"Sent\" after each take", prefs.speakSent, onChange = voice::setSpeakSent)
    Dropdown(
        label = "Catch-up limit",
        options = BluePrefs.CATCH_UP_CHOICES,
        selected = prefs.catchUpMinutes,
        optionLabel = { "$it min — older missed replies are shown, not spoken" },
        onSelect = voice::setCatchUpMinutes,
        modifier = Modifier.fillMaxWidth(),
    )
}

/** Engine, language, the voice filters and the voice itself, with a test sample. */
@Composable
private fun VoicePickSection(tts: TtsViewModel) {
    val state by tts.uiState.collectAsStateWithLifecycle()
    val engine = state.tts
    val canSpeak = engine.initStatus == InitStatus.READY && !state.recording
    Dropdown(
        label = "Engine",
        options = engine.engines,
        selected = engine.engines.firstOrNull { it.packageName == engine.engine },
        optionLabel = { it.label },
        onSelect = { tts.selectEngine(it.packageName) },
        enabled = engine.initStatus != InitStatus.INITIALIZING,
        modifier = Modifier.fillMaxWidth(),
    )
    Dropdown(
        label = "Language",
        options = state.languages,
        selected = state.language,
        optionLabel = Locale::getDisplayName,
        onSelect = tts::selectLanguage,
        enabled = state.languages.isNotEmpty(),
        modifier = Modifier.fillMaxWidth(),
    )
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        FilterChip(
            selected = state.localOnly,
            onClick = { tts.setLocalOnly(!state.localOnly) },
            label = { Text("Local only") },
        )
        FilterChip(
            selected = state.hideNotInstalled,
            onClick = { tts.setHideNotInstalled(!state.hideNotInstalled) },
            label = { Text("Hide not installed") },
        )
    }
    Text(
        "Each reply speaks in its detected language — Automatic picks an offline voice for it.",
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
    Row(verticalAlignment = Alignment.CenterVertically) {
        Dropdown(
            label = "Voice for ${state.language?.displayLanguage ?: "each language"} (${state.voices.size})",
            options = listOf(VoiceChoice(null)) + state.voices.map(::VoiceChoice),
            selected = VoiceChoice(state.selectedVoice),
            optionLabel = { c ->
                c.voice?.let { it.name + if (it.networkRequired) " (network)" else "" } ?: "Automatic"
            },
            onSelect = { tts.selectVoice(it.voice) },
            enabled = state.voices.isNotEmpty(),
            modifier = Modifier.weight(1f),
        )
        if (engine.speaking) {
            Tip("Stop - Stops the sample") {
                IconButton(onClick = tts::stop) { Icon(Icons.Outlined.Stop, contentDescription = "Stop") }
            }
        } else {
            Tip("Test - Reads a short sample with these settings") {
                IconButton(onClick = tts::read, enabled = canSpeak) {
                    Icon(Icons.Outlined.PlayArrow, contentDescription = "Test voice")
                }
            }
        }
    }
}

/** Rate, pitch and the output stream, plus the call-mode note. */
@Composable
private fun PlaybackSection(tts: TtsViewModel) {
    val state by tts.uiState.collectAsStateWithLifecycle()
    // Call mode and the persisted voice settings may have changed elsewhere.
    LifecycleResumeEffect(Unit) {
        tts.onResume()
        onPauseOrDispose { }
    }
    SliderRow("Rate", state.rate, tts::setRate, tts::saveRateAndPitch)
    Row(verticalAlignment = Alignment.CenterVertically) {
        Column(Modifier.weight(1f)) {
            SliderRow("Pitch", state.pitch, tts::setPitch, tts::saveRateAndPitch)
        }
        Tip("Reset - Rate and pitch back to 1.0×") {
            IconButton(onClick = tts::resetRateAndPitch) {
                Icon(Icons.Outlined.RestartAlt, contentDescription = "Reset rate and pitch")
            }
        }
    }
    Dropdown(
        label = "Output",
        options = OutputUsage.entries,
        selected = state.output,
        optionLabel = { it.label },
        onSelect = tts::selectOutput,
        modifier = Modifier.fillMaxWidth(),
    )
    if (state.callMode) {
        Text(
            "Headset in call mode: replies play over the call link.",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
    }
}

/** A voice dropdown row — a null [voice] renders the Automatic option,
 * which resets the language's pick. */
private data class VoiceChoice(val voice: VoiceInfo?)


