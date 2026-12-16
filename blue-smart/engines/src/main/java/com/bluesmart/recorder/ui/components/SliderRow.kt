package com.bluesmart.recorder.ui.components

import androidx.compose.foundation.layout.Column
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Slider
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable

@Composable
fun SliderRow(label: String, value: Float, onChange: (Float) -> Unit, onDone: () -> Unit) {
    Column {
        Text("$label %.2f×".format(value), style = MaterialTheme.typography.bodyMedium)
        Slider(
            value = value,
            onValueChange = onChange,
            onValueChangeFinished = onDone,
            valueRange = 0.5f..2f,
        )
    }
}
