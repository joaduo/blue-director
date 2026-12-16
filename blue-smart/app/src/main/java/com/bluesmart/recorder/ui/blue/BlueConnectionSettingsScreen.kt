package com.bluesmart.recorder.ui.blue

import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import com.bluesmart.recorder.blue.QuickScreen
import com.bluesmart.recorder.ui.components.QuickSectionScreen

/**
 * Where the server is and how the app authenticates, as collapsible
 * sections — the environment picker with its server check, and every
 * env's URL and credentials. Each header carries two pins: the gear
 * mirrors the section into the Blue view's quick settings, the SMS glyph
 * into the SMS view's.
 */
@Composable
fun BlueConnectionSettingsScreen(modifier: Modifier = Modifier) {
    QuickSectionScreen(QuickScreen.CONNECTION, modifier) { section ->
        ConnectionSectionBody(section)
    }
}
