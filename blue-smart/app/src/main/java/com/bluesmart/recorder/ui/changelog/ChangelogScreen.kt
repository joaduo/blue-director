package com.bluesmart.recorder.ui.changelog

import android.content.Context
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.BuildConfig
import org.json.JSONObject

private data class ChangelogEntry(val hash: String, val subject: String, val date: String)
private data class Changelog(val hash: String?, val commits: List<ChangelogEntry>?)

// changelog.json is generated into assets at build time (app/build.gradle.kts
// `generateChangelog`, scripts/gen_changelog.py); the installed app never
// touches .git. Missing file or `commits: null` renders as "unavailable".
private fun loadChangelog(context: Context): Changelog = runCatching {
    val obj = JSONObject(context.assets.open("changelog.json").bufferedReader().use { it.readText() })
    Changelog(
        hash = if (obj.isNull("hash")) null else obj.getString("hash"),
        commits = if (obj.isNull("commits")) null else obj.getJSONArray("commits").let { arr ->
            List(arr.length()) { i ->
                arr.getJSONObject(i).run { ChangelogEntry(getString("hash"), getString("subject"), getString("date")) }
            }
        },
    )
}.getOrDefault(Changelog(null, null))

/** Build hash plus the repo's last meaningful commits, embedded at build time. */
@Composable
fun ChangelogScreen(modifier: Modifier = Modifier) {
    val context = LocalContext.current
    val changelog = remember { loadChangelog(context) }
    Column(modifier.fillMaxSize().padding(horizontal = 16.dp)) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.fillMaxWidth().padding(vertical = 8.dp),
        ) {
            Text("Build ${BuildConfig.VERSION_NAME}", style = MaterialTheme.typography.titleMedium)
            Spacer(Modifier.weight(1f))
            Text(
                changelog.hash?.take(10) ?: "no git metadata",
                fontFamily = FontFamily.Monospace,
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
        HorizontalDivider()
        if (changelog.commits == null) {
            Text(
                "Commit list unavailable for this build.",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.padding(vertical = 16.dp),
            )
        } else {
            LazyColumn {
                items(changelog.commits) { commit ->
                    Column(Modifier.fillMaxWidth().padding(vertical = 8.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Text(
                                commit.hash,
                                fontFamily = FontFamily.Monospace,
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.primary,
                            )
                            Spacer(Modifier.weight(1f))
                            Text(
                                commit.date,
                                style = MaterialTheme.typography.labelSmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                        Text(
                            commit.subject,
                            style = MaterialTheme.typography.bodyMedium,
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis,
                        )
                    }
                }
            }
        }
    }
}
