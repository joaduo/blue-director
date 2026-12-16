package com.bluesmart.recorder.ui.blue

import android.content.Context
import android.content.SharedPreferences
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.ArrowBack
import androidx.compose.material.icons.outlined.ExpandLess
import androidx.compose.material.icons.outlined.ExpandMore
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.outlined.Sms
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.Detection
import com.bluesmart.recorder.blue.QuickPanel
import com.bluesmart.recorder.blue.QuickScreen
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.blue.quickSections
import com.bluesmart.recorder.blue.setQuickShown
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.service.MicLevel
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeState
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeViewModel
import com.bluesmart.recorder.ui.components.Tip
import com.bluesmart.recorder.ui.log.EventLogView
import com.bluesmart.recorder.ui.sms.SmsSectionBody
import com.bluesmart.recorder.ui.theme.LocalRecorderColors

/**
 * The sections pinned into [panel]'s quick settings, live: follows the
 * flags whichever screen flips them. Pair with [setQuickShown] to flip one.
 */
@Composable
fun rememberQuickSections(panel: QuickPanel): State<Set<QuickSection>> {
    val context = LocalContext.current
    val prefs = remember { BluePrefs(context) }
    val sections = remember { mutableStateOf(prefs.quickSections(panel)) }
    DisposableEffect(prefs) {
        val shared = context.getSharedPreferences("blue_smart_prefs", Context.MODE_PRIVATE)
        val listener = SharedPreferences.OnSharedPreferenceChangeListener { _, key ->
            if (BluePrefs.isQuickPinKey(key)) sections.value = prefs.quickSections(panel)
        }
        shared.registerOnSharedPreferenceChangeListener(listener)
        onDispose { shared.unregisterOnSharedPreferenceChangeListener(listener) }
    }
    return sections
}

/** Pins [section] into [panel]'s quick settings, or removes it. */
fun setQuickShown(context: Context, section: QuickSection, panel: QuickPanel, shown: Boolean) {
    BluePrefs(context).setQuickShown(section, panel, shown)
}

/**
 * One pin toggle of a settings section — the Blue gear for the Blue view's
 * panel, the SMS glyph (accent color) for the SMS view's. Tinted while
 * pinned; the tooltip names the panel it feeds.
 */
@Composable
fun QuickPinButton(title: String, panel: QuickPanel, shown: Boolean, onToggle: (Boolean) -> Unit) {
    val sms = panel == QuickPanel.SMS
    Tip(
        if (shown) {
            if (sms) {
                "Hide from SMS quick settings - Remove this section from the SMS view's quick settings"
            } else {
                "Hide from quick settings - Remove this section from the Blue view's quick settings"
            }
        } else {
            if (sms) {
                "Show in SMS quick settings - Mirror this section inside the SMS view's quick settings"
            } else {
                "Show in quick settings - Mirror this section inside the Blue view's quick settings"
            }
        }
    ) {
        IconButton(onClick = { onToggle(!shown) }, modifier = Modifier.size(36.dp)) {
            Icon(
                if (sms) Icons.Outlined.Sms else Icons.Outlined.Settings,
                contentDescription = if (shown) {
                    "Hide $title from ${if (sms) "SMS " else ""}quick settings"
                } else {
                    "Show $title in ${if (sms) "SMS " else ""}quick settings"
                },
                tint = if (shown) {
                    if (sms) LocalRecorderColors.current.smsAccent else MaterialTheme.colorScheme.primary
                } else {
                    MaterialTheme.colorScheme.onSurfaceVariant
                },
                modifier = Modifier.size(18.dp),
            )
        }
    }
}

/**
 * One collapsible settings section: the title, its two quick-settings
 * pins — one per panel — and the expand arrow on the header row.
 */
@Composable
fun QuickSectionBlock(
    section: QuickSection,
    shownBlue: Boolean,
    shownSms: Boolean,
    onToggle: (QuickPanel, Boolean) -> Unit,
    content: @Composable () -> Unit,
) {
    var expanded by rememberSaveable(section.name) { mutableStateOf(true) }
    Column(modifier = Modifier.fillMaxWidth()) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth(),
        ) {
            Text(
                section.title,
                style = MaterialTheme.typography.titleSmall,
                modifier = Modifier.weight(1f).clickable { expanded = !expanded }.padding(vertical = 12.dp),
            )
            QuickPinButton(section.title, QuickPanel.BLUE, shownBlue) { onToggle(QuickPanel.BLUE, it) }
            QuickPinButton(section.title, QuickPanel.SMS, shownSms) { onToggle(QuickPanel.SMS, it) }
            IconButton(onClick = { expanded = !expanded }, modifier = Modifier.size(36.dp)) {
                Icon(
                    if (expanded) Icons.Outlined.ExpandLess else Icons.Outlined.ExpandMore,
                    contentDescription = if (expanded) "Collapse ${section.title}" else "Expand ${section.title}",
                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                    modifier = Modifier.size(20.dp),
                )
            }
        }
        if (expanded) {
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                content()
            }
        }
    }
}

/**
 * A chat view's quick settings: every section pinned for it — any
 * screen's, not just its settings' — in [QuickSection] order, expanded
 * with their titles in one scrolling block. A header on top carries a
 * back button ([onClose]) — the gear that opens the panel can leave the
 * bottom row, so the panel needs its own way back. The bodies are shared
 * with the section screens ([QuickSectionBody]): the Audio sections read
 * the Blue view's live state (mic meter, calibration, take detections);
 * the rest are self-contained. Settings stay shared — an edit here is an
 * edit on the section's screen and in the other panel. [accent] tints
 * the title for the SMS view; [backHint] names what the back returns to.
 */
@Composable
fun QuickSettingsPanel(
    sections: Set<QuickSection>,
    onClose: () -> Unit,
    handsFree: HandsFreeViewModel = viewModel(),
    accent: Color? = null,
    backHint: String = "Return to the chat",
) {
    val state by handsFree.state.collectAsStateWithLifecycle()
    val level by handsFree.micLevel.collectAsStateWithLifecycle()
    val recorder by handsFree.recorder.collectAsStateWithLifecycle()
    val detections by handsFree.detections.collectAsStateWithLifecycle()
    // Leaving the panel ends a measurement still running.
    DisposableEffect(handsFree) { onDispose { handsFree.stopCalibration() } }
    val shown = QuickSection.entries.filter { it in sections }
    Column(
        verticalArrangement = Arrangement.spacedBy(12.dp),
        modifier = Modifier.fillMaxSize().verticalScroll(rememberScrollState()),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth(),
        ) {
            Tip("Back - $backHint") {
                IconButton(onClick = onClose, modifier = Modifier.size(36.dp)) {
                    Icon(
                        Icons.AutoMirrored.Outlined.ArrowBack,
                        contentDescription = "Back",
                        modifier = Modifier.size(20.dp),
                    )
                }
            }
            Text(
                "Quick settings",
                style = MaterialTheme.typography.titleSmall,
                color = accent ?: Color.Unspecified,
            )
        }
        shown.forEachIndexed { index, section ->
            if (index > 0) HorizontalDivider()
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                Text(section.title, style = MaterialTheme.typography.titleSmall)
                QuickSectionBody(
                    section = section,
                    state = state,
                    level = level,
                    calibrating = recorder.calibrating,
                    detections = detections,
                    viewModel = handsFree,
                )
            }
        }
    }
}

/**
 * One section's body inside a quick settings panel — the same dispatch
 * both panels share: the Audio sections take the view's live state, the
 * other screens' bodies are self-contained (own viewmodel, or the global
 * event log). A section's settings are shared — an edit here is an edit on
 * its screen and in the other panel.
 */
@Composable
fun QuickSectionBody(
    section: QuickSection,
    state: HandsFreeState,
    level: MicLevel?,
    calibrating: Boolean,
    detections: List<Detection>,
    viewModel: HandsFreeViewModel,
) {
    when (section.screen) {
        QuickScreen.AUDIO -> AudioSectionBody(
            section = section,
            state = state,
            level = level,
            calibrating = calibrating,
            detections = detections,
            viewModel = viewModel,
        )
        QuickScreen.VOICE -> VoiceSectionBody(section)
        QuickScreen.CONNECTION -> ConnectionSectionBody(section)
        QuickScreen.SMS -> SmsSectionBody(section)
        QuickScreen.LOG -> {
            val entries by EventLog.entries.collectAsStateWithLifecycle()
            EventLogView(
                entries = entries,
                onClear = EventLog::clear,
                modifier = Modifier.fillMaxWidth().height(QUICK_LOG_HEIGHT),
            )
        }
    }
}

/** Height of a log embedded in a scrolling section list (the list itself scrolls inside). */
val QUICK_LOG_HEIGHT = 240.dp
