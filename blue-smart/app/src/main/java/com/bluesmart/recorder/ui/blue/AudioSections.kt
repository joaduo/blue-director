package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.blue.BlueCodec
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.Detection
import com.bluesmart.recorder.blue.MediaKeysRoute
import com.bluesmart.recorder.blue.OriginClass
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.service.MediaAction
import com.bluesmart.recorder.service.MediaSlot
import com.bluesmart.recorder.service.MicLevel
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeState
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeViewModel
import com.bluesmart.recorder.ui.components.Dropdown
import com.bluesmart.recorder.ui.components.IntSliderRow
import com.bluesmart.recorder.ui.components.MicSelector
import com.bluesmart.recorder.ui.components.SwitchRow
import com.bluesmart.recorder.ui.log.EventLogView

/**
 * The shared bodies of the Audio screen's sections — the screen wraps each
 * in a collapsible card, the Blue view's quick settings renders the pinned
 * ones expanded behind its own section title. Sections of other screens
 * render nothing here.
 */
@Composable
fun AudioSectionBody(
    section: QuickSection,
    state: HandsFreeState,
    level: MicLevel?,
    calibrating: Boolean,
    detections: List<Detection>,
    viewModel: HandsFreeViewModel,
) {
    when (section) {
        QuickSection.BOTTOM_BAR -> BottomBarSection(state, viewModel)
        QuickSection.MICROPHONE -> MicrophoneSection(state, viewModel)
        QuickSection.TAKES -> TakesSection(state, viewModel)
        QuickSection.DETECTION -> DetectionSection(state, level, calibrating, detections, viewModel)
        QuickSection.DUCKING -> DuckingSection(state, viewModel)
        QuickSection.AUDIO_EVENTS -> AudioEventsSection()
        else -> Unit
    }
}

/**
 * The event log narrowed to audio events — takes, the mic and call link,
 * music, earcons and the command log's start/stop origins — at a compact
 * height; its history toggle swaps in the persistent command log.
 */
@Composable
private fun AudioEventsSection() {
    val entries by EventLog.entries.collectAsStateWithLifecycle()
    EventLogView(
        entries = entries,
        onClear = EventLog::clear,
        tags = setOf(EventLog.AUDIO),
        modifier = Modifier.fillMaxWidth().height(QUICK_LOG_HEIGHT),
    )
}

/** Which quick toggles the Blue view's bottom row shows next to the record button. */
@Composable
private fun BottomBarSection(state: HandsFreeState, viewModel: HandsFreeViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(
            "Quick toggles next to the record button",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        BottomBarButton.entries.forEach { button ->
            SwitchRow(button.label, button in state.bottomButtons) { viewModel.setBottomButton(button, it) }
        }
    }
}

/** Input device and encoding: the headset call link, codec and quality. */
@Composable
private fun MicrophoneSection(state: HandsFreeState, viewModel: HandsFreeViewModel) {
    MicSelector(options = state.micOptions, selected = state.mic, onSelect = viewModel::selectMic)
    SwitchRow("Keep headset in call mode", state.keepCallMode, onChange = viewModel::setKeepCallMode)
    Dropdown(
        label = "Codec",
        options = BlueCodec.entries,
        selected = state.codec,
        optionLabel = { it.label },
        onSelect = viewModel::setCodec,
        modifier = Modifier.fillMaxWidth(),
    )
    Dropdown(
        label = "Quality",
        options = BluePrefs.BITRATES,
        selected = state.bitrate,
        optionLabel = { "${it / 1000} kbps" },
        onSelect = viewModel::setBitrate,
        enabled = state.codec == BlueCodec.OPUS,
        modifier = Modifier.fillMaxWidth(),
    )
}

/** How a take starts and ends: media keys, the loop, trimming, the limit, allowed origins. */
@Composable
private fun TakesSection(state: HandsFreeState, viewModel: HandsFreeViewModel) {
    Dropdown(
        label = "Media keys route",
        options = MediaKeysRoute.entries,
        selected = state.mediaKeysRoute,
        optionLabel = { it.label },
        onSelect = viewModel::setMediaKeysRoute,
        modifier = Modifier.fillMaxWidth(),
    )
    SwitchRow("Intercept media keys", state.mediaButtons, onChange = viewModel::setMediaButtons)
    Text(
        "Watch, headset and widget keys start takes — routed to the last-opened view or the pinned one above. Off frees them for other apps — the record button here still works and replies keep arriving. What each key does can be remapped below either way.",
        style = MaterialTheme.typography.bodySmall,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
    // Every control remappable to any action — "Nothing" ignores the key
    // and hides the card button for the lockscreen slots. The mapping is
    // a preference, not a live control: editable with the buttons off.
    MediaSlot.entries.forEach { slot ->
        Dropdown(
            label = slot.label,
            options = MediaAction.entries,
            selected = state.mediaMap[slot],
            optionLabel = { it.label },
            onSelect = { viewModel.setMediaAction(slot, it) },
            modifier = Modifier.fillMaxWidth(),
        )
    }
    // Hands-free always ends the take on silence.
    SwitchRow("Hands Free", state.handsFree, onChange = viewModel::setHandsFree)
    IntSliderRow(
        label = "Silence that ends the take",
        value = state.vadSilenceMs,
        range = BluePrefs.VAD_SILENCE_RANGE,
        format = { "$it ms" },
        enabled = state.handsFree,
        onDone = viewModel::setVadSilenceMs,
    )
    // Only lifts a paused hands-free loop — meaningless with it off.
    SwitchRow(
        "Rearm when agent replies",
        state.rearmOnReply,
        enabled = state.handsFree,
        onChange = viewModel::setRearmOnReply,
    )
    SwitchRow("Trim long pauses before sending", state.trimSilences, onChange = viewModel::setTrimSilences)
    IntSliderRow(
        label = "Collapse pauses longer than",
        value = state.trimPauseMs,
        range = BluePrefs.TRIM_PAUSE_RANGE,
        format = { "$it ms" },
        enabled = state.trimSilences,
        onDone = viewModel::setTrimPauseMs,
    )
    Dropdown(
        label = "Max take length",
        options = BluePrefs.MAX_TAKE_CHOICES,
        selected = state.maxTakeSeconds,
        optionLabel = { if (it == 0) "No limit" else "${it / 60} min" },
        onSelect = viewModel::setMaxTakeSeconds,
        modifier = Modifier.fillMaxWidth(),
    )
    Text("Start a take from", style = MaterialTheme.typography.labelLarge)
    OriginClass.entries.forEach { origin ->
        SwitchRow(
            origin.label,
            origin in state.startOrigins,
        ) { viewModel.setStartOrigin(origin, it) }
    }
}
