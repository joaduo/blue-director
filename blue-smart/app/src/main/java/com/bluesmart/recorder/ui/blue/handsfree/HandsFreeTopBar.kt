package com.bluesmart.recorder.ui.blue.handsfree

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.ArrowDropDown
import androidx.compose.material.icons.outlined.Check
import androidx.compose.material.icons.outlined.Menu
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.ChatState
import com.bluesmart.recorder.blue.ConvItem
import com.bluesmart.recorder.blue.PlanGroup
import com.bluesmart.recorder.service.RecorderState
import com.bluesmart.recorder.ui.blue.BlueViewModel
import com.bluesmart.recorder.ui.blue.ConversationDelete
import com.bluesmart.recorder.ui.blue.ConversationFocusToggle
import com.bluesmart.recorder.ui.blue.ConversationPicker
import com.bluesmart.recorder.ui.blue.NewConversationDialog
import com.bluesmart.recorder.ui.blue.PlanPicker
import com.bluesmart.recorder.ui.blue.busColorLabel
import com.bluesmart.recorder.ui.components.Tip

/**
 * The fused header: connection dot and environment dropdown on the left;
 * the conversation picker stretching over the middle; the coupled /
 * independent link toggle, conversation delete, plan drafts and the drawer
 * opener on the right.
 */
@Composable
internal fun HandsFreeTopBar(
    recorder: RecorderState,
    chat: ChatState,
    env: String,
    conversations: List<ConvItem>?,
    planGroups: List<PlanGroup>?,
    onConnect: () -> Unit,
    onEnv: (String) -> Unit,
    onOpenDrawer: () -> Unit,
    viewModel: BlueViewModel,
) {
    val secretaryModels by viewModel.secretaryModels.collectAsStateWithLifecycle()
    var newConvOpen by remember { mutableStateOf(false) }
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(start = 4.dp, top = 4.dp, end = 8.dp),
    ) {
        ConnectDot(env = env, recorder = recorder, onClick = onConnect)
        EnvPicker(env = env, onSelect = onEnv)
        ConversationPicker(
            title = chat.conversationTitle,
            ref = chat.conversationRef,
            items = conversations,
            serverRef = chat.serverRef,
            pinned = chat.focusPinned,
            canConfigureNew = !secretaryModels.isNullOrEmpty(),
            onOpen = {
                viewModel.refreshConversations()
                viewModel.probeSecretaryModels()
            },
            onNew = viewModel::newConversation,
            onConfigureNew = { newConvOpen = true },
            onSelect = viewModel::resumeConversation,
            modifier = Modifier.padding(start = 8.dp).weight(1f),
        )
        ConversationFocusToggle(
            pinned = chat.focusPinned,
            enabled = chat.conversationRef != null,
            onToggle = viewModel::setIndependent,
        )
        ConversationDelete(ref = chat.conversationRef, onDelete = viewModel::deleteConversation)
        PlanPicker(
            groups = planGroups,
            shownRef = chat.conversationRef,
            decoupled = chat.focusPinned,
            onOpen = viewModel::refreshPlans,
            onSelect = viewModel::openPlan,
        )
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
    if (newConvOpen) {
        NewConversationDialog(
            catalog = secretaryModels,
            stickyAgent = viewModel.stickyAgent(),
            stickyModel = viewModel.stickyModel(),
            current = conversations?.firstOrNull { it.ref == chat.conversationRef },
            onFetchAgent = { viewModel.fetchSecretaryModels(it) },
            onConfirm = { agent, model ->
                newConvOpen = false
                viewModel.newConversation(agent, model)
            },
            onDismiss = { newConvOpen = false },
        )
    }
}

/**
 * The bus status dot as the service's on/off switch — a bit bigger than a
 * mere indicator and tappable: while blue mode runs a tap stops the
 * service; stopped, a tap starts it in blue mode.
 */
@Composable
private fun ConnectDot(env: String, recorder: RecorderState, onClick: () -> Unit) {
    val scheme = MaterialTheme.colorScheme
    val (color, label) = busColorLabel(scheme, recorder.blue, recorder.bus, recorder.busError)
    Tip(
        "Secretary bus ($env) - $label · " +
            if (recorder.blue) "tap to stop the service" else "tap to start the service"
    ) {
        IconButton(
            onClick = onClick,
            modifier = Modifier.size(40.dp).semantics { contentDescription = "Secretary bus $label" },
        ) {
            Box(Modifier.size(14.dp).clip(CircleShape).background(color))
        }
    }
}

/**
 * The environment chip as a dropdown — the settings screen's dev/beta
 * switcher. Picking writes the pref; a running service notices it and
 * reconnects on its own.
 */
@Composable
private fun EnvPicker(env: String, onSelect: (String) -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    val scheme = MaterialTheme.colorScheme
    Box {
        Surface(shape = RoundedCornerShape(6.dp), color = scheme.secondaryContainer) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier
                    .clip(RoundedCornerShape(6.dp))
                    .clickable { expanded = true }
                    .padding(horizontal = 6.dp, vertical = 4.dp),
            ) {
                Text(
                    env.ifEmpty { "—" },
                    style = MaterialTheme.typography.labelMedium,
                    color = scheme.onSecondaryContainer,
                )
                Icon(
                    Icons.Outlined.ArrowDropDown,
                    contentDescription = "Switch environment",
                    tint = scheme.onSecondaryContainer,
                    modifier = Modifier.size(16.dp),
                )
            }
        }
        DropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            BluePrefs.ENVS.forEach { option ->
                DropdownMenuItem(
                    text = { Text(option) },
                    trailingIcon = if (option == env) {
                        { Icon(Icons.Outlined.Check, contentDescription = "current environment") }
                    } else {
                        null
                    },
                    onClick = {
                        expanded = false
                        if (option != env) onSelect(option)
                    },
                )
            }
        }
    }
}
