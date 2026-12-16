package com.bluesmart.recorder.ui.blue

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.selection.SelectionContainer
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.outlined.ArrowBack
import androidx.compose.material.icons.outlined.RocketLaunch
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.blue.AgentBackends
import com.bluesmart.recorder.blue.BackendModels
import com.bluesmart.recorder.blue.PlanItem
import com.bluesmart.recorder.ui.components.Dropdown
import com.bluesmart.recorder.ui.components.Tip

/**
 * A plan draft as a full content view — the web client's plan detail
 * column: the draft's markdown with a two-step dispatch. Several projects
 * make the target a required pick, one is taken silently, none lets the
 * server decide; a backend picker shows when the server enables more than
 * one (`GET /agent/agents/backends`), and the choice is remembered per
 * project. A model picker scoped to the chosen backend follows when the
 * server lists its models (`GET /agent/agents/models`); its first entry,
 * "Backend default", sends no model, and a backend change resets to it.
 */
@Composable
fun PlanScreen(
    preview: PlanPreview,
    projects: List<String>?,
    backends: AgentBackends?,
    models: Map<String, BackendModels>?,
    onOpen: () -> Unit,
    savedBackend: (String) -> String?,
    onBackendPicked: (String, String) -> Unit,
    onDispatch: (PlanItem, String?, String?, String?) -> Unit,
    onClose: () -> Unit,
    modifier: Modifier = Modifier,
) {
    LaunchedEffect(preview.plan.path) { onOpen() }
    BackHandler { onClose() }
    var armed by remember(preview.plan.path) { mutableStateOf(false) }
    var project by remember(preview.plan.path) { mutableStateOf<String?>(null) }
    var backend by remember(preview.plan.path) { mutableStateOf<String?>(null) }
    val needsProject = (projects?.size ?: 0) > 1
    val effectiveProject = projects?.takeIf { it.size == 1 }?.first() ?: project
    val enabled = backends?.enabled.orEmpty()
    // A project (re)pick resolves the backend: the project's remembered
    // one if still enabled, else the server's runtime default.
    LaunchedEffect(effectiveProject, backends) {
        backend = effectiveProject?.let(savedBackend)?.takeIf { it in enabled }
            ?: backends?.default?.takeIf { it in enabled }
            ?: enabled.firstOrNull()
    }
    // The model list of the chosen backend; "" = the backend's default
    // (no `model` sent). A backend change resets the pick.
    val backendModels = backend?.let { models?.get(it) }
    var model by remember(preview.plan.path, backend) { mutableStateOf("") }
    // Changing the target, backend or model disarms a pending dispatch.
    LaunchedEffect(effectiveProject, backend, model) { armed = false }
    val canDispatch = !needsProject || effectiveProject != null

    // Eats stray taps so nothing under the view answers them.
    Surface(
        modifier.clickable(
            interactionSource = remember { MutableInteractionSource() },
            indication = null,
            onClick = {},
        ),
    ) {
        Column(Modifier.fillMaxSize()) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier.fillMaxWidth().padding(start = 4.dp, end = 8.dp),
            ) {
                Tip("Back - Close the plan view") {
                    IconButton(onClick = onClose) {
                        Icon(Icons.AutoMirrored.Outlined.ArrowBack, contentDescription = "Back")
                    }
                }
                Text(
                    preview.plan.fileName,
                    style = MaterialTheme.typography.titleMedium,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier.weight(1f).padding(horizontal = 4.dp),
                )
            }
            if (needsProject || projects == null || enabled.size > 1) {
                Row(
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                    modifier = Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, bottom = 8.dp),
                ) {
                    when {
                        needsProject -> Dropdown(
                            label = "Project",
                            options = projects.orEmpty(),
                            selected = project,
                            optionLabel = { it },
                            onSelect = { project = it },
                            modifier = Modifier.weight(1f),
                        )
                        projects == null -> Text(
                            "Loading projects…",
                            style = MaterialTheme.typography.labelSmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            modifier = Modifier.weight(1f),
                        )
                    }
                    if (enabled.size > 1) {
                        Dropdown(
                            label = "Backend",
                            options = enabled,
                            selected = backend,
                            optionLabel = { if (it == backends?.default) "$it ·default" else it },
                            onSelect = {
                                backend = it
                                effectiveProject?.let { p -> onBackendPicked(p, it) }
                            },
                            modifier = Modifier.weight(1f),
                        )
                    }
                }
            }
            if (backendModels != null && backendModels.models.isNotEmpty()) {
                Dropdown(
                    label = "Model",
                    options = listOf("") + backendModels.models.map { it.value },
                    selected = model,
                    optionLabel = {
                        when {
                            it.isEmpty() -> backendModels.default
                                ?.let { d -> "Backend default (${backendModels.label(d)})" }
                                ?: "Backend default"
                            else -> backendModels.label(it)
                        }
                    },
                    onSelect = { model = it },
                    modifier = Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, bottom = 8.dp),
                )
            }
            Box(Modifier.weight(1f).fillMaxWidth().verticalScroll(rememberScrollState()).padding(horizontal = 16.dp)) {
                if (preview.content == null) {
                    CircularProgressIndicator(strokeWidth = 2.dp, modifier = Modifier.padding(16.dp).size(24.dp))
                } else {
                    SelectionContainer {
                        Text(
                            preview.content,
                            style = MaterialTheme.typography.bodySmall,
                            fontFamily = FontFamily.Monospace,
                            modifier = Modifier.padding(bottom = 16.dp),
                        )
                    }
                }
            }
            Button(
                enabled = canDispatch,
                onClick = {
                    if (armed) onDispatch(preview.plan, effectiveProject, backend, model.ifEmpty { null }) else armed = true
                },
                modifier = Modifier.fillMaxWidth().padding(start = 16.dp, end = 16.dp, bottom = 8.dp),
            ) {
                Icon(Icons.Outlined.RocketLaunch, contentDescription = null, modifier = Modifier.size(16.dp))
                Spacer(Modifier.width(6.dp))
                Text(if (armed) "Confirm?" else "Dispatch")
            }
        }
    }
}
