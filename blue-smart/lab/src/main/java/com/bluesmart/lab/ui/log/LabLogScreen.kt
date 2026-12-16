package com.bluesmart.lab.ui.log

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
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.ui.log.EventLogView

/** Engine events, partials and diagnostics with a per-level filter. */
@Composable
fun LabLogScreen(modifier: Modifier = Modifier) {
    val entries by EventLog.entries.collectAsStateWithLifecycle()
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
        }
        EventLogView(
            entries = entries.filter { it.level in levels },
            onClear = EventLog::clear,
            modifier = Modifier.weight(1f),
        )
    }
}
