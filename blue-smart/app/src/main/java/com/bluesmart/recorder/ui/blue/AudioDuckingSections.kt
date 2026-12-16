package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.audio.DuckStrength
import com.bluesmart.recorder.audio.MusicDuckMode
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeState
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeViewModel
import com.bluesmart.recorder.ui.components.SwitchRow
import com.bluesmart.recorder.ui.components.Tip

/**
 * Music quieted while a take records or Blue speaks: one shared criterion
 * until the split switch gives each occasion its own — one exclusive mode
 * per criterion, and only the picked mode's own knob below it.
 */
@Composable
internal fun DuckingSection(state: HandsFreeState, viewModel: HandsFreeViewModel) {
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        SwitchRow("Different while Blue speaks", state.duckSplit, onChange = viewModel::setDuckSplit)
        if (!state.duckSplit) {
            DuckControls(
                mode = state.musicDuckMode,
                strength = state.duckStrength,
                onMode = viewModel::setMusicDuckMode,
                onStrength = viewModel::setDuckStrength,
            )
        } else {
            Text(
                "While you record",
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            DuckControls(
                mode = state.musicDuckMode,
                strength = state.duckStrength,
                onMode = viewModel::setMusicDuckMode,
                onStrength = viewModel::setDuckStrength,
            )
            Text(
                "While Blue speaks",
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            DuckControls(
                mode = state.speakDuckMode,
                strength = state.speakDuckStrength,
                onMode = viewModel::setSpeakDuckMode,
                onStrength = viewModel::setSpeakDuckStrength,
            )
        }
    }
}

/**
 * One ducking criterion: the mode chips, and only the picked mode's own
 * knob below them — the others' are hidden, not greyed.
 */
@Composable
private fun DuckControls(
    mode: MusicDuckMode,
    strength: DuckStrength,
    onMode: (MusicDuckMode) -> Unit,
    onStrength: (DuckStrength) -> Unit,
) {
    ChoiceChips(
        options = MusicDuckMode.entries,
        selected = mode,
        label = { it.label },
        tip = {
            when (it) {
                MusicDuckMode.OFF -> "Off - Music keeps playing"
                MusicDuckMode.DUCK -> "Duck - The system lowers the music and restores it"
                MusicDuckMode.PAUSE -> "Pause - Music apps pause and resume after"
            }
        },
        onSelect = onMode,
    )
    when (mode) {
        MusicDuckMode.DUCK -> ChoiceChips(
            options = DuckStrength.entries,
            selected = strength,
            label = { it.label },
            tip = {
                when (it) {
                    DuckStrength.MEDIUM -> "Medium - The system's normal duck (about -14 dB)"
                    DuckStrength.HIGH -> "High - Strong duck as for an assistant (about -35 dB)"
                }
            },
            onSelect = onStrength,
        )
        MusicDuckMode.OFF, MusicDuckMode.PAUSE -> Unit
    }
}

/** Single-choice chip row: exactly one of [options] is selected. */
@Composable
private fun <T> ChoiceChips(
    options: List<T>,
    selected: T,
    label: (T) -> String,
    tip: (T) -> String,
    onSelect: (T) -> Unit,
) {
    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        options.forEach { option ->
            Tip(tip(option)) {
                FilterChip(
                    selected = option == selected,
                    onClick = { onSelect(option) },
                    label = { Text(label(option)) },
                )
            }
        }
    }
}
