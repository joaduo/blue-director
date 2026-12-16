package com.bluesmart.recorder.ui.components

import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import com.bluesmart.recorder.audio.MicPicker

@Composable
fun MicSelector(
    options: List<MicPicker.MicOption>,
    selected: MicPicker.MicOption?,
    onSelect: (MicPicker.MicOption) -> Unit,
    modifier: Modifier = Modifier,
) {
    Dropdown(
        label = "Microphone input",
        options = options,
        selected = selected,
        optionLabel = { it.label },
        onSelect = onSelect,
        modifier = modifier.fillMaxWidth(),
    )
}
