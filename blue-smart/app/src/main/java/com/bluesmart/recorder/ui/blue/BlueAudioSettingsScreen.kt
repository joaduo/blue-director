package com.bluesmart.recorder.ui.blue

import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.ui.Modifier
import androidx.lifecycle.compose.LifecycleResumeEffect
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.blue.QuickScreen
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeViewModel
import com.bluesmart.recorder.ui.components.QuickSectionScreen

/**
 * Audio settings: the sections that shape takes, the mic and the Blue
 * view's bottom row, as collapsible cards ordered highest-priority first.
 * Each header carries two pins: the gear mirrors the section into the Blue
 * view's quick settings, the SMS glyph into the SMS view's.
 */
@Composable
fun BlueAudioSettingsScreen(modifier: Modifier = Modifier, viewModel: HandsFreeViewModel = viewModel()) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    val level by viewModel.micLevel.collectAsStateWithLifecycle()
    val recorder by viewModel.recorder.collectAsStateWithLifecycle()
    val detections by viewModel.detections.collectAsStateWithLifecycle()

    LifecycleResumeEffect(Unit) {
        viewModel.onResume()
        onPauseOrDispose { }
    }
    // Leaving the view ends a measurement still running.
    DisposableEffect(Unit) { onDispose { viewModel.stopCalibration() } }

    QuickSectionScreen(QuickScreen.AUDIO, modifier) { section ->
        AudioSectionBody(
            section = section,
            state = state,
            level = level,
            calibrating = recorder.calibrating,
            detections = detections,
            viewModel = viewModel,
        )
    }
}
