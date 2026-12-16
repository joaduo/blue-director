package com.bluesmart.recorder.ui.blue

import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import com.bluesmart.recorder.blue.QuickScreen
import com.bluesmart.recorder.ui.components.QuickSectionScreen

/**
 * How the agent's replies are read aloud, as collapsible sections — when
 * blue mode speaks, the voice itself, and playback. Each header carries
 * two pins: the gear mirrors the section into the Blue view's quick
 * settings, the SMS glyph into the SMS view's.
 */
@Composable
fun BlueVoiceSettingsScreen(modifier: Modifier = Modifier) {
    QuickSectionScreen(QuickScreen.VOICE, modifier) { section ->
        VoiceSectionBody(section)
    }
}
