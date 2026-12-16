package com.bluesmart.lab.ui.stt.components

import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.ExpandLess
import androidx.compose.material.icons.outlined.ExpandMore
import androidx.compose.material.icons.outlined.Refresh
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Card
import androidx.compose.material3.Checkbox
import androidx.compose.material3.FilterChip
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.InputChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.bluesmart.recorder.stt.LanguageInfo
import com.bluesmart.recorder.stt.LanguageStatus
import com.bluesmart.recorder.stt.Metrics
import java.util.Locale

fun languageLabel(tag: String): String {
    val name = Locale.forLanguageTag(tag).displayName
    return if (name.isBlank() || name == tag) tag else "$name · $tag"
}

/** Collapsible key/value card. */
@Composable
fun DiagnosticsCard(values: Map<String, Any?>?, onRefresh: () -> Unit) {
    var expanded by rememberSaveable { mutableStateOf(true) }
    Card(modifier = Modifier.fillMaxWidth()) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth().clickable { expanded = !expanded }.padding(start = 12.dp),
        ) {
            Text("Diagnostics", style = MaterialTheme.typography.titleSmall, modifier = Modifier.weight(1f))
            IconButton(onClick = onRefresh) { Icon(Icons.Outlined.Refresh, "Refresh") }
            Icon(if (expanded) Icons.Outlined.ExpandLess else Icons.Outlined.ExpandMore, null, Modifier.padding(end = 12.dp))
        }
        if (expanded) {
            Column(Modifier.padding(start = 12.dp, end = 12.dp, bottom = 12.dp)) {
                if (values == null) Text("checking…", style = MaterialTheme.typography.bodySmall)
                values?.forEach { (k, v) ->
                    Text(
                        "$k: ${if (v is Collection<*>) v.joinToString(", ") else v}",
                        fontFamily = FontFamily.Monospace, fontSize = 11.sp,
                    )
                }
            }
        }
    }
}

/** Selected languages as chips + an "Edit" action. */
@OptIn(ExperimentalLayoutApi::class)
@Composable
fun SelectedLanguages(
    selected: List<String>,
    all: List<LanguageInfo>,
    onRemove: (String) -> Unit,
    onEdit: () -> Unit,
) {
    Column {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text("Languages", style = MaterialTheme.typography.titleSmall, modifier = Modifier.weight(1f))
            TextButton(onClick = onEdit) { Text("Edit") }
        }
        FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            selected.forEach { tag ->
                val status = all.firstOrNull { it.tag == tag }?.status
                InputChip(
                    selected = true,
                    onClick = { onRemove(tag) },
                    label = { Text(languageLabel(tag) + (status?.let { " (${it.label})" } ?: "")) },
                )
            }
        }
        if (selected.size > 1) {
            Text(
                "Several languages: detection among them where supported, otherwise one run per language.",
                style = MaterialTheme.typography.bodySmall,
            )
        }
    }
}

/** Searchable multi-select of every language the engine reports, with downloads. */
@Composable
fun LanguagePickerDialog(
    all: List<LanguageInfo>,
    loading: Boolean,
    selected: List<String>,
    canDownload: Boolean,
    onToggle: (String) -> Unit,
    onDownload: (List<String>) -> Unit,
    onDismiss: () -> Unit,
) {
    var query by remember { mutableStateOf("") }
    var installedOnly by remember { mutableStateOf(false) }
    val filtered = all.filter {
        (!installedOnly || it.status == LanguageStatus.INSTALLED) &&
            (query.isBlank() || languageLabel(it.tag).contains(query, ignoreCase = true))
    }
    val downloadable = selected.filter { tag ->
        all.firstOrNull { it.tag == tag }?.status == LanguageStatus.DOWNLOADABLE
    }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Languages (${selected.size} selected)") },
        text = {
            Column {
                OutlinedTextField(
                    value = query, onValueChange = { query = it },
                    label = { Text("Search") }, singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                FilterChip(
                    selected = installedOnly, onClick = { installedOnly = !installedOnly },
                    label = { Text("Installed only") },
                )
                if (loading) Text("loading…")
                LazyColumn(Modifier.heightIn(max = 360.dp)) {
                    items(filtered, key = { it.tag }) { lang ->
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            modifier = Modifier.fillMaxWidth().clickable { onToggle(lang.tag) },
                        ) {
                            Checkbox(checked = lang.tag in selected, onCheckedChange = { onToggle(lang.tag) })
                            Column(Modifier.weight(1f)) {
                                Text(languageLabel(lang.tag), fontSize = 14.sp)
                                Text(lang.status.label, style = MaterialTheme.typography.bodySmall)
                            }
                        }
                    }
                }
            }
        },
        confirmButton = { TextButton(onClick = onDismiss) { Text("Done") } },
        dismissButton = {
            if (canDownload && downloadable.isNotEmpty()) {
                TextButton(onClick = { onDownload(downloadable) }) { Text("Download ${downloadable.size}") }
            }
        },
    )
}

/** One line of latency numbers. */
@Composable
fun MetricsLine(metrics: Metrics, fromFile: Boolean) {
    val parts = buildList {
        metrics.readyMs?.let { add("ready $it") }
        metrics.firstPartialMs?.let { add("1st partial $it") }
        metrics.speechEndMs?.let { add("end $it") }
        metrics.finalMs?.let { add("final $it") }
        metrics.finalAfterEndMs?.let { add("final−end $it") }
        metrics.audioMs?.let { add("audio $it") }
        metrics.rtf(fromFile)?.let { add("rtf %.2f".format(it)) }
    }
    if (parts.isNotEmpty()) {
        Text(parts.joinToString(" · ") + " ms", fontFamily = FontFamily.Monospace, fontSize = 11.sp)
    }
}
