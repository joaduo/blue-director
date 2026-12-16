package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.outlined.Add
import androidx.compose.material.icons.outlined.ArrowDropDown
import androidx.compose.material.icons.outlined.Check
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.Description
import androidx.compose.material.icons.outlined.FilterList
import androidx.compose.material.icons.outlined.Link
import androidx.compose.material.icons.outlined.LinkOff
import androidx.compose.material.icons.outlined.Tune
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Badge
import androidx.compose.material3.BadgedBox
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ColorScheme
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.blue.BusState
import com.bluesmart.recorder.blue.ConvItem
import com.bluesmart.recorder.blue.PlanGroup
import com.bluesmart.recorder.blue.PlanItem
import com.bluesmart.recorder.blue.SecretaryModels
import com.bluesmart.recorder.ui.components.Dropdown
import com.bluesmart.recorder.ui.components.Tip
import kotlinx.coroutines.delay

/**
 * The header's conversation switcher — the web client's conversations
 * drawer as a dropdown: a pill with the current title that lists the
 * recent conversations, marks the live one, and offers a fresh chat.
 * Fetches on every open; switching only asks the server — the bus's
 * `conversation_changed` moves the chat itself. The "New conversation"
 * row creates on the sticky agent/model picks; its trailing tune icon
 * (only once [canConfigureNew] — the director answered the picker probe)
 * opens the agent/model dialog instead. The check marks the row shown
 * here; while [pinned] (decoupled) and the server-current [serverRef] is
 * another row, that row gets a small dot.
 */
@Composable
internal fun ConversationPicker(
    title: String?,
    ref: String?,
    items: List<ConvItem>?,
    canConfigureNew: Boolean,
    onOpen: () -> Unit,
    onNew: () -> Unit,
    onConfigureNew: () -> Unit,
    onSelect: (String) -> Unit,
    modifier: Modifier = Modifier,
    serverRef: String? = ref,
    pinned: Boolean = false,
) {
    var expanded by remember { mutableStateOf(false) }
    LaunchedEffect(expanded) { if (expanded) onOpen() }
    val scheme = MaterialTheme.colorScheme
    Box(modifier) {
        Surface(shape = RoundedCornerShape(6.dp), color = scheme.secondaryContainer) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier
                    .clip(RoundedCornerShape(6.dp))
                    .clickable { expanded = true }
                    .padding(horizontal = 6.dp, vertical = 2.dp),
            ) {
                Text(
                    title?.takeIf { it.isNotBlank() } ?: ref ?: "Conversations",
                    style = MaterialTheme.typography.labelMedium,
                    color = scheme.onSecondaryContainer,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
                Icon(
                    Icons.Outlined.ArrowDropDown,
                    contentDescription = "Switch conversation",
                    tint = scheme.onSecondaryContainer,
                    modifier = Modifier.size(16.dp),
                )
            }
        }
        DropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            DropdownMenuItem(
                text = { Text("New conversation") },
                leadingIcon = { Icon(Icons.Outlined.Add, contentDescription = null) },
                // The inner clickable eats the tap — the row's own onClick doesn't fire.
                trailingIcon = if (canConfigureNew) {
                    {
                        Tip("Agent & model - Pick which secretary agent the new conversation runs on") {
                            Icon(
                                Icons.Outlined.Tune,
                                contentDescription = "Pick agent and model",
                                tint = scheme.onSurfaceVariant,
                                modifier = Modifier
                                    .size(28.dp)
                                    .clip(CircleShape)
                                    .clickable {
                                        expanded = false
                                        onConfigureNew()
                                    }
                                    .padding(5.dp),
                            )
                        }
                    }
                } else {
                    null
                },
                onClick = {
                    expanded = false
                    onNew()
                },
            )
            when {
                items == null -> DropdownMenuItem(text = { Text("Loading…") }, enabled = false, onClick = {})
                items.isEmpty() -> DropdownMenuItem(text = { Text("No conversations") }, enabled = false, onClick = {})
                else -> items.forEach { c ->
                    val current = c.ref == ref
                    val serverCurrent = pinned && c.ref == serverRef && !current
                    DropdownMenuItem(
                        text = {
                            Column {
                                Row(verticalAlignment = Alignment.CenterVertically) {
                                    if (c.busy) {
                                        Box(Modifier.size(6.dp).clip(CircleShape).background(Color(0xFF34D399)))
                                        Spacer(Modifier.size(6.dp))
                                    }
                                    if (serverCurrent) {
                                        Tip("Server current - The conversation coupled clients follow") {
                                            Box(
                                                Modifier
                                                    .size(6.dp)
                                                    .clip(CircleShape)
                                                    .background(Color(0xFF38BDF8))
                                                    .semantics { contentDescription = "server current" },
                                            )
                                        }
                                        Spacer(Modifier.size(6.dp))
                                    }
                                    Text(
                                        c.title?.takeIf { it.isNotBlank() } ?: "untitled",
                                        style = MaterialTheme.typography.bodyMedium,
                                        color = if (current) scheme.primary else Color.Unspecified,
                                        maxLines = 1,
                                        overflow = TextOverflow.Ellipsis,
                                    )
                                }
                                Text(
                                    buildString {
                                        append(c.ref)
                                        append(" · ").append(c.msgCount).append(" msgs")
                                        if (c.queued > 0) append(" · ").append(c.queued).append(" queued")
                                    },
                                    style = MaterialTheme.typography.labelSmall,
                                    color = scheme.onSurfaceVariant,
                                )
                            }
                        },
                        trailingIcon = if (current) {
                            { Icon(Icons.Outlined.Check, contentDescription = "current conversation") }
                        } else {
                            null
                        },
                        onClick = {
                            expanded = false
                            if (!current) onSelect(c.ref)
                        },
                    )
                }
            }
        }
    }
}

/**
 * The modal behind the "New conversation" row's tune icon: pick the
 * secretary agent and model the fresh conversation runs on, prefilled
 * with the sticky picks ([stickyAgent]/[stickyModel]). Agents come from
 * the probe's `agents` (a new one appears without an app update); a pick
 * fetches that agent's model list via [onFetchAgent] — a spinner row
 * while it loads, its `default` (or the sticky model when still offered)
 * preselected. Confirm reports the pair for the caller to store and
 * create with; cancel changes nothing. [current] supplies the subtitle
 * showing which agent/model the live conversation runs on.
 */
@Composable
internal fun NewConversationDialog(
    catalog: Map<String, SecretaryModels>?,
    stickyAgent: String?,
    stickyModel: String?,
    current: ConvItem?,
    onFetchAgent: (String) -> Unit,
    onConfirm: (agent: String?, model: String?) -> Unit,
    onDismiss: () -> Unit,
) {
    val scheme = MaterialTheme.colorScheme
    // Any successful response carries the whole agent list + the
    // configured defaults — identical across agents.
    val catalogEntry = catalog?.values?.firstOrNull { it.error == null }
    val agents = catalogEntry?.agents.orEmpty()
    var agent by remember {
        mutableStateOf(
            stickyAgent?.takeIf { it in agents }
                ?: catalogEntry?.defaultAgent?.takeIf { it in agents }
                ?: agents.firstOrNull()
                .orEmpty()
        )
    }
    var model by remember { mutableStateOf(stickyModel.orEmpty()) }
    val entry = agent.takeIf { it.isNotEmpty() }?.let { catalog?.get(it) }
    LaunchedEffect(agent) { if (agent.isNotEmpty() && catalog?.get(agent) == null) onFetchAgent(agent) }
    // A pick not in the fetched list (e.g. a renamed sticky model) falls
    // back to the agent's default.
    LaunchedEffect(entry) {
        if (entry != null && model.isNotEmpty() && entry.models.none { it.value == model }) {
            model = ""
        }
    }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("New conversation") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                current?.agent?.let {
                    Text(
                        "Current: $it · ${current.model ?: "default"}",
                        style = MaterialTheme.typography.labelSmall,
                        color = scheme.onSurfaceVariant,
                    )
                }
                Dropdown(
                    label = "Agent",
                    options = agents,
                    selected = agent.takeIf { it.isNotEmpty() },
                    optionLabel = { if (it == catalogEntry?.defaultAgent) "$it ·default" else it },
                    onSelect = { picked ->
                        agent = picked
                        // Sticky model if still offered, else the new agent's default.
                        model = stickyModel.orEmpty()
                    },
                    modifier = Modifier.fillMaxWidth(),
                )
                when {
                    entry == null -> Row(verticalAlignment = Alignment.CenterVertically) {
                        CircularProgressIndicator(strokeWidth = 2.dp, modifier = Modifier.size(18.dp))
                        Spacer(Modifier.size(8.dp))
                        Text(
                            "Loading models…",
                            style = MaterialTheme.typography.labelMedium,
                            color = scheme.onSurfaceVariant,
                        )
                    }
                    entry.error != null -> Text(
                        "Models unavailable: ${entry.error}",
                        style = MaterialTheme.typography.labelSmall,
                        color = scheme.error,
                    )
                    else -> Dropdown(
                        label = "Model",
                        options = listOf("") + entry.models.map { it.value },
                        selected = model,
                        optionLabel = { value ->
                            when {
                                value.isEmpty() -> entry.default
                                    ?.let { "Agent default (${entry.label(it)})" }
                                    ?: "Agent default"
                                else -> entry.label(value)
                            }
                        },
                        onSelect = { model = it },
                        modifier = Modifier.fillMaxWidth(),
                    )
                }
            }
        },
        confirmButton = {
            TextButton(onClick = { onConfirm(agent.ifEmpty { null }, model.ifEmpty { null }) }) {
                Text("Create")
            }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("Cancel") }
        },
    )
}

/**
 * The link toggle beside the conversation picker: coupled (default) the
 * phone follows the server-current conversation and a pick switches every
 * coupled client; independent it keeps its own conversation — picks and
 * new conversations move only this phone. The active (independent) state
 * is tinted amber.
 */
@Composable
internal fun ConversationFocusToggle(pinned: Boolean, enabled: Boolean, onToggle: (Boolean) -> Unit) {
    Tip(
        if (pinned) {
            "Independent - Tap to follow the server current conversation again"
        } else {
            "Following server current - Tap to keep this conversation independent"
        }
    ) {
        IconButton(
            onClick = { onToggle(!pinned) },
            enabled = enabled || pinned,
            modifier = Modifier.size(36.dp),
        ) {
            Icon(
                if (pinned) Icons.Outlined.LinkOff else Icons.Outlined.Link,
                contentDescription = if (pinned) "Independent conversation" else "Following server conversation",
                tint = if (pinned) Color(0xFFF59E0B) else MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(20.dp),
            )
        }
    }
}

/**
 * The trash beside the conversation picker deletes the selected conversation.
 * Two taps like the web drawer's armed delete: the first turns the icon red
 * for a few seconds, the second removes it — pending plans move to Archive
 * General, realized plans and their sessions are purged. Deleting the live
 * conversation makes the server switch first; the bus moves the chat.
 */
@Composable
internal fun ConversationDelete(ref: String?, onDelete: (String) -> Unit) {
    var armed by remember { mutableStateOf(false) }
    LaunchedEffect(armed) {
        if (armed) {
            delay(4_000)
            armed = false
        }
    }
    Tip(
        if (armed) {
            "Confirm delete - Tap again to delete this conversation"
        } else {
            "Delete conversation - Archives pending plans, purges realized ones"
        }
    ) {
        IconButton(
            onClick = {
                if (armed) {
                    armed = false
                    ref?.let(onDelete)
                } else {
                    armed = true
                }
            },
            enabled = ref != null,
            modifier = Modifier.size(36.dp),
        ) {
            Icon(
                Icons.Outlined.Delete,
                contentDescription = "Delete conversation",
                tint = if (armed) MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(20.dp),
            )
        }
    }
}

/**
 * A plan group belongs to the shown conversation when its owner [PlanGroup.ref]
 * matches it; while coupled, the server's `current` flag is the fallback for
 * groups with no resolvable owner — while decoupled it names somebody else's
 * conversation and must not match.
 */
internal fun isOwnPlanGroup(g: PlanGroup, shownRef: String?, decoupled: Boolean): Boolean =
    (g.ref != null && g.ref == shownRef) || (g.current && !decoupled)

/**
 * The header's plan-drafts dropdown — the web client's plans drawer as a
 * menu: the shown conversation's drafts (all groups on the filter
 * toggle, like its ListFilter), each opening a preview that dispatches.
 * The icon's badge counts this conversation's drafts. [shownRef] is the
 * conversation on screen — pinned while [decoupled], server-current
 * otherwise.
 */
@Composable
internal fun PlanPicker(
    groups: List<PlanGroup>?,
    shownRef: String?,
    decoupled: Boolean,
    onOpen: () -> Unit,
    onSelect: (PlanItem) -> Unit,
) {
    var expanded by remember { mutableStateOf(false) }
    var showAll by remember { mutableStateOf(false) }
    LaunchedEffect(expanded) { if (expanded) onOpen() }
    val scheme = MaterialTheme.colorScheme
    val ownCount = groups?.filter { isOwnPlanGroup(it, shownRef, decoupled) }?.sumOf { it.plans.size } ?: 0
    Box {
        Tip("Plan drafts - View a plan or dispatch it to the coding agent") {
            IconButton(onClick = { expanded = true }) {
                BadgedBox(badge = { if (ownCount > 0) Badge { Text("$ownCount") } }) {
                    Icon(Icons.Outlined.Description, contentDescription = "Plan drafts")
                }
            }
        }
        DropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            DropdownMenuItem(
                text = { Text(if (showAll) "This conversation only" else "All conversations") },
                leadingIcon = { Icon(Icons.Outlined.FilterList, contentDescription = null) },
                // Stays open — the toggle re-filters the list in place.
                onClick = { showAll = !showAll },
            )
            val shown = groups.orEmpty().let {
                if (showAll) it else it.filter { g -> isOwnPlanGroup(g, shownRef, decoupled) }
            }
            when {
                groups == null -> DropdownMenuItem(text = { Text("Loading…") }, enabled = false, onClick = {})
                shown.none { it.plans.isNotEmpty() } ->
                    DropdownMenuItem(text = { Text("No plan drafts") }, enabled = false, onClick = {})
                else -> shown.forEach { g ->
                    if (showAll && g.plans.isNotEmpty()) {
                        Text(
                            g.label,
                            style = MaterialTheme.typography.labelSmall,
                            color = scheme.onSurfaceVariant,
                            modifier = Modifier.padding(horizontal = 16.dp, vertical = 4.dp),
                        )
                    }
                    g.plans.forEach { p ->
                        DropdownMenuItem(
                            text = {
                                Row(verticalAlignment = Alignment.CenterVertically) {
                                    dispatchDotColor(p)?.let { color ->
                                        Box(Modifier.size(8.dp).clip(CircleShape).background(color))
                                        Spacer(Modifier.size(8.dp))
                                    }
                                    Column {
                                        Text(
                                            p.fileName,
                                            style = MaterialTheme.typography.bodyMedium,
                                            maxLines = 1,
                                            overflow = TextOverflow.Ellipsis,
                                        )
                                        Text(
                                            p.modifiedShort,
                                            style = MaterialTheme.typography.labelSmall,
                                            color = scheme.onSurfaceVariant,
                                        )
                                    }
                                }
                            },
                            onClick = {
                                expanded = false
                                onSelect(p)
                            },
                        )
                    }
                }
            }
        }
    }
}

/** The dot's colour for a dispatched draft — the web client's PlanRow states. */
private fun dispatchDotColor(plan: PlanItem): Color? = plan.dispatchState?.let { state ->
    when {
        !plan.dispatchDone -> Color(0xFFFBBF24)
        state == "error" -> Color(0xFFEF4444)
        state == "interrupted" -> Color(0xFF71717A)
        else -> Color(0xFF34D399)
    }
}

internal fun busColorLabel(scheme: ColorScheme, running: Boolean, bus: BusState, error: String?) = when {
    !running -> scheme.outline to "blue mode off"
    bus == BusState.CONNECTED -> Color(0xFF43A047) to "connected"
    bus == BusState.CONNECTING -> Color(0xFFFFB300) to "connecting"
    else -> scheme.error to ("offline" + (error?.let { " — $it" } ?: ""))
}

/** `dev` / `beta` chip and a dot for the bus connection. */
@Composable
internal fun BusIndicator(env: String, bus: BusState, error: String?, running: Boolean) {
    val scheme = MaterialTheme.colorScheme
    val (color, label) = busColorLabel(scheme, running, bus, error)
    Tip("Secretary bus ($env) - $label") {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.semantics { contentDescription = "Secretary bus $label" },
        ) {
            Box(Modifier.size(10.dp).clip(CircleShape).background(color))
            Spacer(Modifier.size(6.dp))
            Surface(shape = RoundedCornerShape(6.dp), color = scheme.secondaryContainer) {
                Text(
                    env.ifEmpty { "—" },
                    style = MaterialTheme.typography.labelMedium,
                    color = scheme.onSecondaryContainer,
                    modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
                )
            }
        }
    }
}
