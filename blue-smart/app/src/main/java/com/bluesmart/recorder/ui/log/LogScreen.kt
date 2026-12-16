package com.bluesmart.recorder.ui.log

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.bluesmart.recorder.blue.QuickPanel
import com.bluesmart.recorder.blue.QuickSection
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.ui.blue.QuickPinButton
import com.bluesmart.recorder.ui.blue.rememberQuickSections
import com.bluesmart.recorder.ui.blue.setQuickShown

/**
 * Full-screen event log with a per-level filter, for in-app debugging. Two
 * pins sit next to the filters: the log can mirror into the Blue view's
 * quick settings, the SMS view's, or both.
 */
@Composable
fun LogScreen(modifier: Modifier = Modifier) {
    val context = LocalContext.current
    val entries by EventLog.entries.collectAsStateWithLifecycle()
    val quickBlue by rememberQuickSections(QuickPanel.BLUE)
    val quickSms by rememberQuickSections(QuickPanel.SMS)
    var levels by remember { mutableStateOf(EventLog.Level.entries.toSet()) }
    Column(modifier.fillMaxSize().padding(horizontal = 16.dp)) {
        Row(
            horizontalArrangement = Arrangement.spacedBy(8.dp),
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth(),
        ) {
            EventLog.Level.entries.forEach { level ->
                FilterChip(
                    selected = level in levels,
                    onClick = { levels = if (level in levels) levels - level else levels + level },
                    label = { Text(level.name.lowercase()) },
                )
            }
            Spacer(Modifier.weight(1f))
            QuickPinButton(QuickSection.LOG.title, QuickPanel.BLUE, QuickSection.LOG in quickBlue) {
                setQuickShown(context, QuickSection.LOG, QuickPanel.BLUE, it)
            }
            QuickPinButton(QuickSection.LOG.title, QuickPanel.SMS, QuickSection.LOG in quickSms) {
                setQuickShown(context, QuickSection.LOG, QuickPanel.SMS, it)
            }
        }
        EventLogView(
            entries = entries.filter { it.level in levels },
            onClear = EventLog::clear,
            modifier = Modifier.weight(1f),
        )
    }
}
