package com.bluesmart.recorder.ui

import android.content.Intent
import android.net.Uri
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.consumeWindowInsets
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.ExitToApp
import androidx.compose.material.icons.automirrored.outlined.OpenInNew
import androidx.compose.material.icons.outlined.BugReport
import androidx.compose.material.icons.outlined.GraphicEq
import androidx.compose.material.icons.outlined.History
import androidx.compose.material.icons.outlined.Link
import androidx.compose.material.icons.outlined.Loop
import androidx.compose.material.icons.outlined.Menu
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.outlined.Sms
import androidx.compose.material.icons.outlined.Tune
import androidx.compose.material3.AssistChip
import androidx.compose.material3.Badge
import androidx.compose.material3.BadgedBox
import androidx.compose.material3.DrawerValue
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LocalContentColor
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalDrawerSheet
import androidx.compose.material3.ModalNavigationDrawer
import androidx.compose.material3.NavigationDrawerItem
import androidx.compose.material3.NavigationDrawerItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.rememberDrawerState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLayoutDirection
import androidx.compose.ui.unit.LayoutDirection
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import androidx.navigation.NavGraph.Companion.findStartDestination
import androidx.navigation.compose.NavHost
import androidx.navigation.compose.composable
import androidx.navigation.compose.currentBackStackEntryAsState
import androidx.navigation.compose.rememberNavController
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.ChatView
import com.bluesmart.recorder.blue.lastView
import com.bluesmart.recorder.sms.SmsHub
import com.bluesmart.recorder.service.RecorderState
import com.bluesmart.recorder.service.ServiceStatus
import com.bluesmart.recorder.ui.blue.BlueAudioSettingsScreen
import com.bluesmart.recorder.ui.blue.BlueConnectionSettingsScreen
import com.bluesmart.recorder.ui.blue.BlueHandsFreeScreen
import com.bluesmart.recorder.ui.blue.BlueViewModel
import com.bluesmart.recorder.ui.blue.BlueVoiceSettingsScreen
import com.bluesmart.recorder.ui.changelog.ChangelogScreen
import com.bluesmart.recorder.ui.log.LogScreen
import com.bluesmart.recorder.ui.sms.SmsChatScreen
import com.bluesmart.recorder.ui.sms.SmsSettingsScreen
import com.bluesmart.recorder.ui.theme.LocalRecorderColors
import kotlinx.coroutines.launch

private enum class Screen(
    val route: String,
    val title: String,
    val icon: ImageVector,
) {
    Blue("blue/hands-free", "Blue", Icons.Outlined.Loop),
    Sms("sms/chat", "SMS", Icons.Outlined.Sms),
    BlueAudio("blue/audio", "Audio", Icons.Outlined.Tune),
    BlueVoice("blue/voice", "Voice", Icons.Outlined.GraphicEq),
    BlueConnection("blue/connection", "Connection", Icons.Outlined.Link),
    SmsSettings("sms/settings", "SMS settings", Icons.Outlined.Settings),
    Log("log", "Log", Icons.Outlined.BugReport),
    Changelog("changelog", "Changelog", Icons.Outlined.History);
}

/**
 * App shell: top bar + a navigation drawer on the **right**.
 *
 * Material3's drawer only opens from the start edge, so the drawer runs in
 * RTL (start = right) and both its sheet and the content are switched back
 * to LTR. Swipe right→left opens it, left→right closes it.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun AppShell(onExit: () -> Unit) {
    val navController = rememberNavController()
    val drawerState = rememberDrawerState(DrawerValue.Closed)
    val scope = rememberCoroutineScope()
    val backStackEntry by navController.currentBackStackEntryAsState()
    val route = backStackEntry?.destination?.route
    val current = Screen.entries.firstOrNull { it.route == route } ?: Screen.Blue
    fun navigate(target: String) = navController.navigate(target) {
        popUpTo(navController.graph.findStartDestination().id) { saveState = true }
        launchSingleTop = true
        restoreState = true
    }
    val status by ServiceStatus.state.collectAsStateWithLifecycle()
    val chat by BlueChat.state.collectAsStateWithLifecycle()

    // The drawer's "Blue Client" jump lives at shell level — its URL arrives
    // on this model's channel whatever screen is showing.
    val context = LocalContext.current
    // Cold starts land on the last-opened chat view — the same one the
    // AUTO media-keys route drives.
    val startRoute = remember {
        if (BluePrefs(context).lastView == ChatView.SMS) Screen.Sms.route else Screen.Blue.route
    }
    val smsUnread by SmsHub.get(context).unread.collectAsStateWithLifecycle()
    val blueViewModel: BlueViewModel = viewModel()
    LaunchedEffect(Unit) {
        blueViewModel.openUrl.collect { url ->
            try {
                context.startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url)))
            } catch (_: Exception) { // no browser installed
            }
        }
    }

    CompositionLocalProvider(LocalLayoutDirection provides LayoutDirection.Rtl) {
        ModalNavigationDrawer(
            drawerState = drawerState,
            gesturesEnabled = true,
            drawerContent = {
                CompositionLocalProvider(LocalLayoutDirection provides LayoutDirection.Ltr) {
                    DrawerContent(
                        status = status,
                        unread = chat.unread,
                        smsUnread = smsUnread,
                        current = current,
                        onNavigate = { screen ->
                            scope.launch { drawerState.close() }
                            navigate(screen.route)
                        },
                        onOpenWebClient = {
                            scope.launch { drawerState.close() }
                            blueViewModel.openWebClient()
                        },
                        onExit = onExit,
                    )
                }
            },
        ) {
            CompositionLocalProvider(LocalLayoutDirection provides LayoutDirection.Ltr) {
                Scaffold(
                    topBar = {
                        // The chat screens own their whole top row — no app bar.
                        if (current != Screen.Blue && current != Screen.Sms) {
                            TopAppBar(
                                title = { Text(current.title) },
                                actions = {
                                    IconButton(onClick = { scope.launch { drawerState.open() } }) {
                                        Icon(Icons.Outlined.Menu, contentDescription = "Open menu")
                                    }
                                },
                            )
                        }
                    },
                ) { padding ->
                    NavHost(
                        navController = navController,
                        startDestination = startRoute,
                        // Consumed so a screen's imePadding() adds only what the keyboard covers beyond the bars.
                        modifier = Modifier.padding(padding).consumeWindowInsets(padding),
                    ) {
                        composable(Screen.Blue.route) {
                            BlueHandsFreeScreen(
                                onOpenDrawer = { scope.launch { drawerState.open() } },
                            )
                        }
                        composable(Screen.Sms.route) {
                            SmsChatScreen(
                                onOpenDrawer = { scope.launch { drawerState.open() } },
                                onOpenSettings = { navigate(Screen.SmsSettings.route) },
                            )
                        }
                        composable(Screen.BlueAudio.route) { BlueAudioSettingsScreen() }
                        composable(Screen.BlueVoice.route) { BlueVoiceSettingsScreen() }
                        composable(Screen.BlueConnection.route) { BlueConnectionSettingsScreen() }
                        composable(Screen.SmsSettings.route) { SmsSettingsScreen() }
                        composable(Screen.Log.route) { LogScreen() }
                        composable(Screen.Changelog.route) { ChangelogScreen() }
                    }
                }
            }
        }
    }

    // Registered after the screens so an open drawer wins Back over them.
    BackHandler(enabled = drawerState.isOpen) { scope.launch { drawerState.close() } }
}

@Composable
private fun DrawerContent(
    status: RecorderState,
    unread: Int,
    smsUnread: Int,
    current: Screen,
    onNavigate: (Screen) -> Unit,
    onOpenWebClient: () -> Unit,
    onExit: () -> Unit,
) {
    // The SMS entry carries the mode's accent so it is recognizable at a glance.
    val smsAccent = LocalRecorderColors.current.smsAccent
    ModalDrawerSheet {
        Row(modifier = Modifier.padding(start = 28.dp, end = 16.dp, top = 24.dp, bottom = 12.dp)) {
            Text("Blue Smart", style = MaterialTheme.typography.titleLarge)
            Spacer(Modifier.width(12.dp))
            AssistChip(
                onClick = {},
                label = {
                    Text(
                        when {
                            status.connecting -> "connecting"
                            status.recording -> "recording"
                            status.running -> status.mode.label
                            else -> "stopped"
                        }
                    )
                },
            )
        }
        Screen.entries.forEach { screen ->
            // The three settings screens read as one group under a small,
            // non-navigating header between separators.
            if (screen == Screen.BlueAudio) {
                HorizontalDivider(modifier = Modifier.padding(vertical = 8.dp, horizontal = 28.dp))
                Text(
                    "Settings",
                    style = MaterialTheme.typography.labelMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    modifier = Modifier.padding(horizontal = 28.dp, vertical = 8.dp),
                )
            }
            if (screen == Screen.Log) {
                HorizontalDivider(modifier = Modifier.padding(vertical = 8.dp, horizontal = 28.dp))
            }
            NavigationDrawerItem(
                label = { Text(screen.title) },
                icon = {
                    BadgedBox(badge = {
                        if ((screen == Screen.Blue && unread > 0) || (screen == Screen.Sms && smsUnread > 0)) {
                            Badge()
                        }
                    }) {
                        Icon(
                            screen.icon,
                            contentDescription = null,
                            tint = if (screen == Screen.Sms) smsAccent else LocalContentColor.current,
                        )
                    }
                },
                selected = screen == current,
                onClick = { onNavigate(screen) },
                modifier = Modifier.padding(NavigationDrawerItemDefaults.ItemPadding),
            )
        }
        HorizontalDivider(modifier = Modifier.padding(vertical = 8.dp, horizontal = 28.dp))
        NavigationDrawerItem(
            label = { Text("Blue Client") },
            icon = { Icon(Icons.AutoMirrored.Outlined.OpenInNew, contentDescription = null) },
            selected = false,
            onClick = onOpenWebClient,
            modifier = Modifier.padding(NavigationDrawerItemDefaults.ItemPadding),
        )
        NavigationDrawerItem(
            label = { Text("Exit") },
            icon = { Icon(Icons.AutoMirrored.Outlined.ExitToApp, contentDescription = null) },
            selected = false,
            onClick = onExit,
            modifier = Modifier.padding(NavigationDrawerItemDefaults.ItemPadding),
        )
    }
}
