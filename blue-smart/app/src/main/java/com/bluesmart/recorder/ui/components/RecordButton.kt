package com.bluesmart.recorder.ui.components

import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.tooling.preview.Preview
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.bluesmart.recorder.service.Phase
import com.bluesmart.recorder.ui.theme.BlueSmartTheme
import com.bluesmart.recorder.ui.theme.LocalRecorderColors

/** Round record/send button: grey idle, amber connecting, red + pulsing send while recording. */
@Composable
fun RecordButton(phase: Phase, onClick: () -> Unit, modifier: Modifier = Modifier, size: Dp = 48.dp) {
    val colors = LocalRecorderColors.current
    val active = phase != Phase.IDLE
    val alpha = if (active) {
        val transition = rememberInfiniteTransition(label = "pulse")
        transition.animateFloat(
            initialValue = 1f,
            targetValue = 0.45f,
            animationSpec = infiniteRepeatable(tween(700, easing = LinearEasing), RepeatMode.Reverse),
            label = "pulseAlpha",
        ).value
    } else {
        1f
    }
    val fill = when (phase) {
        Phase.CONNECTING -> colors.connecting
        Phase.RECORDING -> colors.recording
        Phase.IDLE -> colors.idle
    }
    Box(
        contentAlignment = Alignment.Center,
        modifier = modifier
            .size(size)
            .alpha(alpha)
            .clip(CircleShape)
            .background(fill)
            .then(if (active) Modifier else Modifier.border(3.dp, colors.idleStroke, CircleShape))
            .clickable(onClick = onClick),
    ) {
        if (phase == Phase.RECORDING) {
            // A take is open: the tap finishes and sends it — a paper
            // plane like the notification panel's send face.
            Icon(
                Icons.AutoMirrored.Filled.Send,
                contentDescription = "Stop and send",
                tint = Color.White,
                modifier = Modifier.size(size * 0.45f),
            )
        } else {
            Text(if (active) "■" else "●", color = Color.White, fontSize = (size.value * 0.375f).sp)
        }
    }
}

@Preview(showBackground = true)
@Composable
private fun RecordButtonPreview() {
    BlueSmartTheme(darkTheme = false) {
        Row {
            Phase.entries.forEach { phase ->
                Box(modifier = Modifier.padding(8.dp), contentAlignment = Alignment.Center) {
                    RecordButton(phase, onClick = {})
                }
            }
        }
    }
}
