package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.ChatView
import com.bluesmart.recorder.blue.lastView
import com.bluesmart.recorder.service.Phase
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeChat
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeControls
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeTopBar
import com.bluesmart.recorder.ui.blue.handsfree.HandsFreeViewModel
import com.bluesmart.recorder.ui.blue.handsfree.MicLevelBar
import com.bluesmart.recorder.ui.blue.handsfree.SilenceWindowBar
import com.bluesmart.recorder.ui.blue.handsfree.TextPromptRow
import com.bluesmart.recorder.ui.components.rememberThreadOpenScroll

/**
 * Hands-free: one screen for the whole conversation — no app bar. The single
 * top row fuses what used to be two headers: the connection dot (tap to
 * stop the service), the environment dropdown, the conversation picker,
 * the delete and plan icons, and the drawer opener. The chat fills the
 * middle edge to edge — or quick settings: the settings sections pinned
 * behind the gear. The bottom row holds the gear (only while some section
 * is pinned), the quick toggles picked on the Audio screen, the status
 * marquee, a slot — a cancel X while a take is open, a queue icon while a
 * turn runs, a record-resume mic while it only speaks — and the record
 * button at the far right. The Text prompt
 * toggle opens a typed-prompt row just above it; the keyboard shrinks the
 * chat rather than covering the controls. A hairline at the
 * very bottom counts down the VAD's silence window, and a second hairline
 * just above it tracks the live mic level against the voice threshold.
 * While a reply is in
 * flight the record button interrupts it and starts the take; the queue
 * icon opens a take that sends once the turn closes, and the mic icon
 * opens one that pauses the speech in flight until the take ends.
 */
@Composable
fun BlueHandsFreeScreen(
    modifier: Modifier = Modifier,
    onOpenDrawer: () -> Unit = {},
    viewModel: HandsFreeViewModel = viewModel(),
    blueViewModel: BlueViewModel = viewModel(),
) {
    val state by viewModel.state.collectAsStateWithLifecycle()
    val recorder by viewModel.recorder.collectAsStateWithLifecycle()
    val level by viewModel.micLevel.collectAsStateWithLifecycle()
    val detections by viewModel.detections.collectAsStateWithLifecycle()
    val chat by BlueChat.state.collectAsStateWithLifecycle()
    val conversations by blueViewModel.conversations.collectAsStateWithLifecycle()
    val planGroups by blueViewModel.planGroups.collectAsStateWithLifecycle()
    val projects by blueViewModel.projects.collectAsStateWithLifecycle()
    val backends by blueViewModel.backends.collectAsStateWithLifecycle()
    val models by blueViewModel.models.collectAsStateWithLifecycle()
    val planPreview by blueViewModel.planPreview.collectAsStateWithLifecycle()
    var configOpen by rememberSaveable { mutableStateOf(false) }
    var textOpen by rememberSaveable { mutableStateOf(false) }
    // Open lands on the newest message; the state lives above the
    // quick-settings swap so closing the panel keeps the exact position.
    val chatScroll = rememberThreadOpenScroll(
        chat.messages.size + if (chat.progress != null) 1 else 0,
    )
    // Removing the toggle from the bottom row closes its input row too.
    val textAvailable = BottomBarButton.TEXT_ENTRY in state.bottomButtons
    LaunchedEffect(textAvailable) { if (!textAvailable) textOpen = false }

    // Leaving the view ends a measurement still running.
    DisposableEffect(Unit) { onDispose { viewModel.stopCalibration() } }

    // A reply streaming or being read: the record button cuts in, and the
    // slot offers a queue take while the turn runs or a record-resume
    // take while it only speaks.
    val busy = recorder.turnRunning || recorder.speaking
    // The gear is a bottom-bar toggle like its siblings — and still only
    // makes sense while some section is pinned into quick settings.
    val gearAvailable =
        BottomBarButton.SETTINGS_GEAR in state.bottomButtons && state.quickSections.isNotEmpty()

    // The last-opened view: cold starts land here and AUTO-routed media
    // keys follow it.
    val context = LocalContext.current
    LaunchedEffect(Unit) { BluePrefs(context).lastView = ChatView.BLUE }

    // The keyboard shrinks the chat instead of covering the controls.
    Column(modifier.fillMaxSize().imePadding()) {
        HandsFreeTopBar(
            recorder = recorder,
            chat = chat,
            env = state.env,
            conversations = conversations,
            planGroups = planGroups,
            onConnect = viewModel::toggleService,
            onEnv = viewModel::setEnv,
            onOpenDrawer = onOpenDrawer,
            viewModel = blueViewModel,
        )

        Box(
            modifier = Modifier
                .weight(1f)
                .fillMaxWidth()
                .padding(horizontal = 8.dp),
        ) {
            // The gear only opens the panel: once open it stays until
            // closed from inside — even if the gear leaves the row
            // mid-session. Unpinning every section still closes it.
            if (configOpen && state.quickSections.isNotEmpty()) {
                QuickSettingsPanel(
                    sections = state.quickSections,
                    onClose = { configOpen = false },
                    handsFree = viewModel,
                )
            } else {
                HandsFreeChat(chat = chat, recorder = recorder, openScroll = chatScroll)
            }
            // An open draft takes the whole chat area — the header and
            // the bottom controls stay live around it.
            planPreview?.let { preview ->
                PlanScreen(
                    preview = preview,
                    projects = projects,
                    backends = backends,
                    models = models,
                    onOpen = {
                        blueViewModel.refreshProjects()
                        blueViewModel.refreshBackends()
                        blueViewModel.refreshModels()
                    },
                    savedBackend = blueViewModel::savedBackendFor,
                    onBackendPicked = blueViewModel::rememberBackend,
                    onDispatch = blueViewModel::dispatchPlan,
                    onClose = blueViewModel::closePlanPreview,
                    modifier = Modifier.fillMaxSize(),
                )
            }
        }

        if (textOpen && textAvailable) {
            TextPromptRow(onSend = viewModel::sendTextPrompt)
        }

        HandsFreeControls(
            recorder = recorder,
            busy = busy,
            handsFree = state.handsFree,
            // Music mode cedes the keys to the player — shown, not the pref.
            mediaButtons = state.mediaButtons && !recorder.musicMode,
            musicMode = recorder.musicMode,
            muted = state.muted,
            bottomButtons = state.bottomButtons,
            gearAvailable = gearAvailable,
            configOpen = configOpen && gearAvailable,
            textOpen = textOpen && textAvailable,
            onText = { textOpen = !textOpen },
            onGear = {
                // Closing the settings ends a measurement still running.
                if (configOpen) viewModel.stopCalibration()
                configOpen = !configOpen
            },
            onHandsFree = { viewModel.setHandsFree(!state.handsFree) },
            onMuted = { viewModel.setMuted(!state.muted) },
            onMediaButtons = { viewModel.setMediaButtons(!(state.mediaButtons && !recorder.musicMode)) },
            onCancel = viewModel::cancelRecording,
            onRetry = viewModel::retryFailedTake,
            onRecord = if (recorder.phase == Phase.IDLE && busy) {
                viewModel::interruptAndRecord
            } else {
                viewModel::toggleRecording
            },
            onQueue = viewModel::toggleRecording,
        )
        MicLevelBar(level = level, threshold = state.silenceThreshold)
        SilenceWindowBar(level)
    }
}
