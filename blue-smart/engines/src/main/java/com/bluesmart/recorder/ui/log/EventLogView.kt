package com.bluesmart.recorder.ui.log

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.History
import androidx.compose.material3.Icon
import androidx.compose.material3.IconToggleButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.sp
import com.bluesmart.recorder.log.CommandLog
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.ui.components.Tip

/**
 * "Event log" header with a Clear button and the log lines (newest first).
 * The history toggle shows the persistent command log instead: who started
 * and stopped each take, across app restarts. [tags] narrows the event log
 * to entries carrying one of them (e.g. [EventLog.AUDIO]); null shows all.
 * Clear always empties the whole log — a tagged view is a filter, not a store.
 */
@Composable
fun EventLogView(
    entries: List<EventLog.Entry>,
    onClear: () -> Unit,
    modifier: Modifier = Modifier,
    tags: Set<String>? = null,
) {
    val context = LocalContext.current
    val shown = remember(entries, tags) { if (tags == null) entries else entries.filter { it.tag in tags } }
    var commands by remember { mutableStateOf(false) }
    var reload by remember { mutableIntStateOf(0) }
    // Re-read when switching to it, after a clear, and when the live log moves.
    val commandLines = remember(commands, reload, entries.firstOrNull()) {
        if (commands) CommandLog.read(context) else emptyList()
    }
    Column(modifier) {
        Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.fillMaxWidth()) {
            Text(if (commands) "Command log" else "Event log", modifier = Modifier.weight(1f))
            Tip("Command log - Who started and stopped each take, kept across restarts") {
                IconToggleButton(checked = commands, onCheckedChange = { commands = it }) {
                    Icon(Icons.Outlined.History, contentDescription = "Show command log")
                }
            }
            TextButton(onClick = {
                if (commands) {
                    CommandLog.clear(context)
                    reload++
                } else {
                    onClear()
                }
            }) { Text("Clear") }
        }
        LazyColumn(modifier = Modifier.fillMaxWidth().weight(1f)) {
            if (commands) {
                items(commandLines) { line ->
                    Text(line, fontFamily = FontFamily.Monospace, fontSize = 11.sp, lineHeight = 14.sp)
                }
            } else {
                items(shown) { entry ->
                    Text(
                        entry.line,
                        fontFamily = FontFamily.Monospace,
                        fontSize = 11.sp,
                        lineHeight = 14.sp,
                        color = when (entry.level) {
                            EventLog.Level.ERROR -> MaterialTheme.colorScheme.error
                            EventLog.Level.DEBUG -> MaterialTheme.colorScheme.onSurfaceVariant
                            EventLog.Level.INFO -> MaterialTheme.colorScheme.onSurface
                        },
                    )
                }
            }
        }
    }
}
