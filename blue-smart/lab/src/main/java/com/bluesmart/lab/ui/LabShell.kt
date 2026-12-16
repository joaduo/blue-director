package com.bluesmart.lab.ui

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.List
import androidx.compose.material.icons.outlined.AutoAwesome
import androidx.compose.material.icons.outlined.BugReport
import androidx.compose.material.icons.outlined.Cloud
import androidx.compose.material.icons.outlined.PhoneAndroid
import androidx.compose.material.icons.outlined.RecordVoiceOver
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.NavigationDrawerItem
import androidx.compose.material3.NavigationDrawerItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.rememberDrawerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.dp
import com.bluesmart.lab.ui.log.LabLogScreen
import com.bluesmart.lab.ui.stt.SttEngineScreen
import com.bluesmart.lab.ui.stt.TranscriptsScreen
import com.bluesmart.lab.ui.tts.TtsScreen
import com.bluesmart.recorder.stt.EngineKind
import kotlinx.coroutines.launch

private enum class LabScreen(val title: String, val icon: ImageVector) {
    SttGoogle("Google", Icons.Outlined.Cloud),
    SttOnDevice("On-device", Icons.Outlined.PhoneAndroid),
    SttMlKit("ML Kit", Icons.Outlined.AutoAwesome),
    Transcripts("Transcripts", Icons.AutoMirrored.Outlined.List),
    Tts("TTS", Icons.Outlined.RecordVoiceOver),
    Log("Log", Icons.Outlined.BugReport),
}

/**
 * Bench shell: one entry per engine plus the transcripts, TTS and log views,
 * in a navigation drawer on the **right** — same pattern as the app's
 * `AppShell`. Material3's drawer only opens from the start edge, so the
 * drawer runs in RTL (start = right) and both its sheet and the content are
 * switched back to LTR. Swipe right→left opens it, left→right closes it.
 */
@Composable
fun LabShell() {
    var screenName by rememberSaveable { mutableStateOf(LabScreen.SttGoogle.name) }
    var transcriptFile by remember { mutableStateOf<String?>(null) }
    val current = LabScreen.entries.firstOrNull { it.name == screenName } ?: LabScreen.SttGoogle
    val drawerState = rememberDrawerState(DrawerValue.Closed)
    val scope = rememberCoroutineScope()

    CompositionLocalProvider(LocalLayoutDirection provides LayoutDirection.Rtl) {
        ModalNavigationDrawer(
            drawerState = drawerState,
            gesturesEnabled = true,
            drawerContent = {
                CompositionLocalProvider(LocalLayoutDirection provides LayoutDirection.Ltr) {
                    ModalDrawerSheet {
                        Text(
                            "BlueSmart Lab",
                            style = MaterialTheme.typography.titleLarge,
                            modifier = Modifier.padding(start = 28.dp, end = 16.dp, top = 24.dp, bottom = 12.dp),
                        )
                        LabScreen.entries.forEach { s ->
                            NavigationDrawerItem(
                                label = { Text(s.title) },
                                icon = { Icon(s.icon, contentDescription = null) },
                                selected = current == s,
                                onClick = {
                                    scope.launch { drawerState.close() }
                                    screenName = s.name
                                },
                                modifier = Modifier.padding(NavigationDrawerItemDefaults.ItemPadding),
                            )
                        }
                    }
                }
            },
        ) {
            CompositionLocalProvider(LocalLayoutDirection provides LayoutDirection.Ltr) {
                Scaffold { padding ->
                    val modifier = Modifier.fillMaxSize().padding(padding)
                    when (current) {
                        LabScreen.SttGoogle -> SttEngineScreen(
                            EngineKind.ANDROID_GOOGLE,
                            onOpenTranscript = { transcriptFile = it; screenName = LabScreen.Transcripts.name },
                            modifier = modifier,
                        )
                        LabScreen.SttOnDevice -> SttEngineScreen(
                            EngineKind.ANDROID_ON_DEVICE,
                            onOpenTranscript = { transcriptFile = it; screenName = LabScreen.Transcripts.name },
                            modifier = modifier,
                        )
                        LabScreen.SttMlKit -> SttEngineScreen(
                            EngineKind.MLKIT,
                            onOpenTranscript = { transcriptFile = it; screenName = LabScreen.Transcripts.name },
                            modifier = modifier,
                        )
                        LabScreen.Transcripts -> TranscriptsScreen(initialFile = transcriptFile, modifier = modifier)
                        LabScreen.Tts -> TtsScreen(modifier = modifier)
                        LabScreen.Log -> LabLogScreen(modifier = modifier)
                    }
                }
            }
        }
    }

    // Registered after the screens so an open drawer wins Back over them.
    BackHandler(enabled = drawerState.isOpen) { scope.launch { drawerState.close() } }
}
