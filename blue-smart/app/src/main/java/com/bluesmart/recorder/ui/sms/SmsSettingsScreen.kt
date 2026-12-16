package com.bluesmart.recorder.ui.sms

import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import com.bluesmart.recorder.blue.QuickScreen
import com.bluesmart.recorder.ui.components.QuickSectionScreen

/**
 * The SMS settings — the server phone number, the verbosity sent in the
 * `__hdr` line, history reset and the record button's STT, as collapsible
 * sections. Each header carries two pins: the gear mirrors the section
 * into the Blue view's quick settings, the SMS glyph into the SMS view's.
 */
@Composable
fun SmsSettingsScreen(modifier: Modifier = Modifier) {
    QuickSectionScreen(QuickScreen.SMS, modifier) { section ->
        SmsSectionBody(section)
    }
}
