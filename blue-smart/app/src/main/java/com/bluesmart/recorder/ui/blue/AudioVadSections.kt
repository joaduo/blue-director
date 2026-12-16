package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.MyLocation
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Slider
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.blue.Detection
import com.bluesmart.recorder.blue.ThresholdScale
import com.bluesmart.recorder.blue.UploadOutcome
import com.bluesmart.recorder.service.MicLevel
import com.bluesmart.recorder.ui.components.Tip
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeState
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeViewModel
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** The local voice/silence call: threshold, live meters and the take detection report. */
@Composable
internal fun DetectionSection(
    state: HandsFreeState,
    level: MicLevel?,
    calibrating: Boolean,
    detections: List<Detection>,
    viewModel: HandsFreeViewModel,
) {
    ThresholdSection(
        enabled = state.thresholdEnabled,
        threshold = state.silenceThreshold,
        calibrating = calibrating,
        onToggle = viewModel::setThresholdEnabled,
        onSlider = viewModel::setSilenceThreshold,
        onCalibrate = viewModel::toggleCalibration,
    )
    LevelMeter(level = level, threshold = state.silenceThreshold, calibrating = calibrating)
    SilenceMeter(level = level, calibrating = calibrating)
    Text("Take detection", style = MaterialTheme.typography.labelLarge)
    DetectionReport(detections)
}
/**
 * The voice threshold, optional: off hands every voice/silence decision to
 * the server; on, the slider cuts live and the crosshair toggles a
 * measure-only mic capture — the slider ratchets up to the loudest level
 * heard until it is tapped again.
 */
@Composable
private fun ThresholdSection(
    enabled: Boolean,
    threshold: Int,
    calibrating: Boolean,
    onToggle: (Boolean) -> Unit,
    onSlider: (Int) -> Unit,
    onCalibrate: () -> Unit,
) {
    Column {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(
                if (enabled) "Voice threshold — $threshold" else "Voice threshold — off, the server decides",
                style = MaterialTheme.typography.bodyMedium,
                color = if (enabled) {
                    MaterialTheme.colorScheme.onSurface
                } else {
                    MaterialTheme.colorScheme.onSurfaceVariant
                },
                modifier = Modifier.weight(1f),
            )
            Tip(
                if (calibrating) {
                    "Calibrate - Measuring the mic; the threshold follows the loudest level — tap to stop"
                } else {
                    "Calibrate - Measure the mic without recording; the threshold rises to the loudest level"
                }
            ) {
                if (calibrating) {
                    // Always stoppable, even if the threshold was switched off mid-measure.
                    FilledIconButton(onClick = onCalibrate, enabled = true) {
                        Icon(
                            Icons.Outlined.MyLocation,
                            contentDescription = "Stop measuring",
                            modifier = Modifier.size(20.dp),
                        )
                    }
                } else {
                    IconButton(onClick = onCalibrate, enabled = enabled) {
                        Icon(
                            Icons.Outlined.MyLocation,
                            contentDescription = "Measure the mic level",
                            modifier = Modifier.size(20.dp),
                        )
                    }
                }
            }
            Switch(checked = enabled, onCheckedChange = onToggle)
        }
        Slider(
            value = ThresholdScale.posOf(threshold.toFloat()),
            onValueChange = { onSlider(ThresholdScale.thresholdAt(it)) },
            valueRange = 0f..1f,
            enabled = enabled,
        )
    }
}

/**
 * Live mic level against the silence threshold, on the slider's scale: the
 * level bar crosses the marker exactly when the gate counts the frame as
 * voice. The effective cut follows the adaptive noise floor, so it may sit
 * right of the slider in a loud room.
 */
@Composable
private fun LevelMeter(level: MicLevel?, threshold: Int, calibrating: Boolean) {
    val scheme = MaterialTheme.colorScheme
    fun pos(rms: Float) = ThresholdScale.posOf(rms * 1000)
    val enter = level?.enterRms ?: threshold / 1000f
    val mark = pos(enter).coerceIn(0.001f, 0.999f)
    val fill = level?.let { pos(it.rms) } ?: 0f
    val adapted = level != null && level.enterRms > threshold / 1000f + 0.0005f

    Column {
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .height(12.dp)
                .clip(RoundedCornerShape(6.dp)),
        ) {
            // Left of the cut reads as silence, right of it as voice.
            Box(Modifier.fillMaxWidth(mark).fillMaxHeight().background(scheme.surfaceVariant))
            Box(
                Modifier.align(Alignment.CenterEnd)
                    .fillMaxWidth(1f - mark)
                    .fillMaxHeight()
                    .background(scheme.primaryContainer)
            )
            Box(
                Modifier.fillMaxWidth(fill)
                    .fillMaxHeight()
                    .background(if (level?.voice == true) Color(0xFF43A047) else scheme.outline)
            )
            // The cut marker sits at the zone boundary.
            Box(Modifier.fillMaxWidth(mark).fillMaxHeight()) {
                Box(
                    Modifier.align(Alignment.CenterEnd)
                        .size(2.dp, 12.dp)
                        .background(scheme.primary)
                )
            }
        }
        Text(
            if (level == null) {
                if (calibrating) "measuring — waiting for the mic" else "mic closed · cut at ${threshold}"
            } else {
                "level %.3f · cut %.3f".format(level.rms, enter) +
                    if (adapted) " (adapted, slider %.3f)".format(threshold / 1000f) else ""
            },
            style = MaterialTheme.typography.labelSmall,
            color = scheme.onSurfaceVariant,
            modifier = Modifier.padding(top = 4.dp),
        )
    }
}

/**
 * The VAD's silence run in the same style as the mic level: it fills while
 * quiet accumulates — toward the no-speech discard before any voice, toward
 * the auto-send after — and empties on the next voice frame.
 */
@Composable
private fun SilenceMeter(level: MicLevel?, calibrating: Boolean) {
    val scheme = MaterialTheme.colorScheme
    val armed = level != null && level.quietLimitMs > 0
    val progress = if (armed) (level.quietMs.toFloat() / level.quietLimitMs).coerceIn(0f, 1f) else 0f

    Column {
        Box(
            modifier = Modifier
                .fillMaxWidth()
                .height(12.dp)
                .clip(RoundedCornerShape(6.dp))
                .background(scheme.surfaceVariant),
        ) {
            if (progress > 0f) {
                Box(
                    Modifier.fillMaxWidth(progress)
                        .fillMaxHeight()
                        .background(scheme.tertiary)
                )
            }
        }
        Text(
            when {
                level == null -> if (calibrating) "measuring — waiting for the mic" else "silence detector idle — no take open"
                level.measuring -> "measuring only — no take open, nothing is sent"
                !armed -> "VAD off — the take ends on tap or at the take limit"
                level.vadVoiced -> "silence ${level.quietMs} ms / ${level.quietLimitMs} ms — sends at the cut"
                else -> "no speech yet ${level.quietMs} ms / ${level.quietLimitMs} ms — discards at the cut"
            },
            style = MaterialTheme.typography.labelSmall,
            color = if (armed && progress >= 0.8f) scheme.error else scheme.onSurfaceVariant,
            modifier = Modifier.padding(top = 4.dp),
        )
    }
}

/** The filter's recent verdicts and its on-device success rate against the server VAD. */
@Composable
private fun DetectionReport(detections: List<Detection>) {
    val scheme = MaterialTheme.colorScheme
    if (detections.isEmpty()) {
        Text(
            "No takes yet — each finished take shows what the server's VAD heard.",
            style = MaterialTheme.typography.bodySmall,
            color = scheme.onSurfaceVariant,
        )
        return
    }
    val reported = detections.count { it.serverSpeech != null }
    val slipped = detections.count { it.slippedThrough }
    val filtered = detections.count { it.outcome == UploadOutcome.SILENT && it.serverSpeech == null }
    Text(
        "$slipped of $reported uploaded takes were silence on the server · " +
            "$filtered dropped on-device",
        style = MaterialTheme.typography.bodySmall,
        color = if (slipped > 0) scheme.error else scheme.onSurfaceVariant,
    )
    Column(verticalArrangement = Arrangement.spacedBy(2.dp), modifier = Modifier.padding(top = 4.dp)) {
        detections.takeLast(6).reversed().forEach { d ->
            val outcome = stringResource(d.outcome.label)
            val text = when {
                d.outcome == UploadOutcome.SILENT && d.serverSpeech == null -> "dropped on-device"
                d.serverSpeech == false ->
                    "server: silence only" + if (d.outcome == UploadOutcome.SENT) " — sent anyway" else ""
                d.serverSpeech == true ->
                    if (d.outcome == UploadOutcome.SENT) "server: speech" else "server: speech, $outcome"
                else -> outcome
            }
            Text(
                "${detectionTime.format(Date(d.atMs))} · $text",
                style = MaterialTheme.typography.labelSmall,
                color = when {
                    d.slippedThrough -> scheme.error
                    d.serverSpeech == true -> scheme.primary
                    else -> scheme.onSurfaceVariant
                },
            )
        }
    }
}

private val detectionTime get() = SimpleDateFormat("HH:mm:ss", Locale.getDefault())
