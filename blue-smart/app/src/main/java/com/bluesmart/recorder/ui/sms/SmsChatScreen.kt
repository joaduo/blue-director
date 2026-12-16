package com.bluesmart.recorder.ui.sms

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Menu
import androidx.compose.material.icons.outlined.MusicOff
import androidx.compose.material.icons.outlined.Sms
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.ChatView
import com.bluesmart.recorder.blue.lastView
import com.bluesmart.recorder.sms.SmsDir
import com.bluesmart.recorder.sms.SmsStatus
import com.bluesmart.recorder.ui.blue.QuickSettingsPanel
import com.bluesmart.recorder.ui.components.Tip
import com.bluesmart.recorder.ui.components.rememberThreadOpenScroll
import com.bluesmart.recorder.ui.theme.LocalRecorderColors
import kotlinx.coroutines.delay

/**
 * The SMS thread: same layout grammar as the Blue chat — a slim top row,
 * the message list, a composer and a button bar with the record button at
 * the far right. Messages render the RAW wire body, `__hdr` control line
 * included (that is the point of the debug-visible view); TTS speaks only
 * the payload. The gear opens this screen's pinned quick settings.
 */
@Composable
fun SmsChatScreen(
    modifier: Modifier = Modifier,
    onOpenDrawer: () -> Unit = {},
    onOpenSettings: () -> Unit = {},
    viewModel: SmsViewModel = viewModel(),
) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    val messages by viewModel.messages.collectAsStateWithLifecycle()
    var configOpen by rememberSaveable { mutableStateOf(false) }
    // Open lands on the newest message; the state lives above the
    // quick-settings swap so closing the panel keeps the exact position.
    val threadScroll = rememberThreadOpenScroll(messages.size)
    val gearAvailable = BottomBarButton.SETTINGS_GEAR in state.bottomButtons &&
        state.quickSections.isNotEmpty()
    // The last-opened view: cold starts land here and AUTO-routed media
    // keys follow it.
    val context = LocalContext.current
    LaunchedEffect(Unit) { BluePrefs(context).lastView = ChatView.SMS }
    // The dot's "believed live" ages on its own — a minute tick recomputes it.
    val now by produceState(System.currentTimeMillis()) {
        while (true) {
            delay(SESSION_DOT_TICK_MS)
            value = System.currentTimeMillis()
        }
    }
    val lastSentAt = messages.lastOrNull { it.dir == SmsDir.OUT && it.status == SmsStatus.SENT }?.at

    Column(modifier.fillMaxSize().imePadding()) {
        SmsTopBar(
            serverNumber = state.serverNumber,
            musicMode = state.musicMode,
            sessionLive = sessionLive(lastSentAt, state.sessionEndedAt, now),
            onEndSession = viewModel::endSession,
            onOpenSettings = onOpenSettings,
            onOpenDrawer = onOpenDrawer,
        )

        Box(
            modifier = Modifier
                .weight(1f)
                .fillMaxWidth()
                .padding(horizontal = 8.dp),
        ) {
            if (configOpen && gearAvailable) {
                QuickSettingsPanel(
                    sections = state.quickSections,
                    onClose = { configOpen = false },
                    accent = LocalRecorderColors.current.smsAccent,
                    backHint = "Return to the thread",
                )
            } else {
                SmsThread(
                    messages = messages,
                    openScroll = threadScroll,
                    speakingMessageId = state.speakingMessageId,
                    onSpeak = viewModel::toggleSpeak,
                    onResend = viewModel::resend,
                )
            }
        }

        if (state.composerVisible) {
            SmsComposerRow(
                draft = state.draft,
                enabled = state.serverNumber.isNotBlank(),
                listening = state.listening,
                sendPending = state.sendOnTakeEnd,
                onDraft = viewModel::setDraft,
                onSend = { viewModel.send() },
            )
        }

        SmsControls(
            state = state,
            gearAvailable = gearAvailable,
            configOpen = configOpen && gearAvailable,
            onGear = { configOpen = !configOpen },
            onHandsFree = { viewModel.setHandsFree(!state.handsFree) },
            onTextPrompt = { viewModel.setTextPromptVisible(!state.textPromptVisible) },
            onMediaButtons = { viewModel.setMediaButtons(!(state.mediaButtons && !state.serviceMusicMode)) },
            onMuted = { viewModel.setMuted(!state.muted) },
            onRecord = viewModel::toggleRecording,
            onCancelTake = viewModel::cancelTake,
        )
    }
}

/** The session dot recomputes against the idle window once a minute. */
private const val SESSION_DOT_TICK_MS = 60_000L
/**
 * The slim header: the session dot (green while the session is believed
 * live — a sent outbound inside the idle window, newer than the last
 * `ses=off`; tapping it texts a header-only `__hdr ses=off`), the SMS
 * icon and the server-number chip — a tap opens the SMS settings — then
 * the music-mode flag and the drawer opener.
 */
@Composable
private fun SmsTopBar(
    serverNumber: String,
    musicMode: Boolean,
    sessionLive: Boolean,
    onEndSession: () -> Unit,
    onOpenSettings: () -> Unit,
    onOpenDrawer: () -> Unit,
) {
    val scheme = MaterialTheme.colorScheme
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(start = 8.dp, top = 4.dp, end = 8.dp),
    ) {
        Tip(
            if (sessionLive) {
                "SMS session live - Tap to end it (texts __hdr ses=off to the server)"
            } else {
                "SMS session ended - Tap ends it on the server anyway (__hdr ses=off)"
            }
        ) {
            IconButton(
                onClick = onEndSession,
                modifier = Modifier.size(36.dp).semantics {
                    contentDescription = if (sessionLive) "SMS session live" else "SMS session ended"
                },
            ) {
                Box(
                    modifier = Modifier
                        .size(10.dp)
                        .clip(CircleShape)
                        .background(
                            if (sessionLive) {
                                LocalRecorderColors.current.smsAccent
                            } else {
                                LocalRecorderColors.current.idle
                            }
                        ),
                )
            }
        }
        Tip("SMS - Plain-text chat with the secretary over SMS") {
            Icon(
                Icons.Outlined.Sms,
                contentDescription = null,
                tint = LocalRecorderColors.current.smsAccent,
                modifier = Modifier.size(20.dp),
            )
        }
        Tip(
            if (serverNumber.isBlank()) {
                "Server phone - Not set; tap to open SMS settings and pick the number"
            } else {
                "Server phone - The Blue SMS handset next to the director; tap for SMS settings"
            }
        ) {
            Surface(
                onClick = onOpenSettings,
                shape = RoundedCornerShape(6.dp),
                color = scheme.secondaryContainer,
            ) {
                Text(
                    serverNumber.ifBlank { "no number" },
                    style = MaterialTheme.typography.labelMedium,
                    color = scheme.onSecondaryContainer,
                    modifier = Modifier.padding(horizontal = 6.dp, vertical = 4.dp),
                )
            }
        }
        if (musicMode) {
            Tip("Music mode - The agent muted the phone; replies are painted, not spoken") {
                Icon(
                    Icons.Outlined.MusicOff,
                    contentDescription = "Music mode",
                    tint = scheme.tertiary,
                    modifier = Modifier.padding(start = 8.dp).size(18.dp),
                )
            }
        }
        Box(modifier = Modifier.weight(1f))
        Tip("Menu - Open the app's navigation drawer") {
            IconButton(onClick = onOpenDrawer, modifier = Modifier.size(36.dp)) {
                Icon(
                    Icons.Outlined.Menu,
                    contentDescription = "Open menu",
                    modifier = Modifier.size(20.dp),
                )
            }
        }
    }
}
