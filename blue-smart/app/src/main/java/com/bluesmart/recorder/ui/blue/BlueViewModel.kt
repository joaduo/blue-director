package com.bluesmart.recorder.ui.blue

import android.app.Application
import android.content.Intent
import android.widget.Toast
import androidx.core.content.ContextCompat
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.bluesmart.recorder.R
import com.bluesmart.recorder.blue.AgentBackends
import com.bluesmart.recorder.blue.BackendModels
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.BluePrefs
import com.bluesmart.recorder.blue.BlueUploader
import com.bluesmart.recorder.blue.ConvItem
import com.bluesmart.recorder.blue.PlanGroup
import com.bluesmart.recorder.blue.PlanItem
import com.bluesmart.recorder.blue.SecretaryApi
import com.bluesmart.recorder.blue.SecretaryModels
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.blue.parseNewConversationRef
import com.bluesmart.recorder.blue.dispatchBackend
import com.bluesmart.recorder.blue.secretaryAgent
import com.bluesmart.recorder.blue.secretaryModel
import com.bluesmart.recorder.blue.setDispatchBackend
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.service.RecordingMediaService
import com.bluesmart.recorder.service.ServiceMode
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.receiveAsFlow
import kotlinx.coroutines.launch

/** The plan draft open in the preview dialog; [content] null while it loads. */
data class PlanPreview(val plan: PlanItem, val content: String?)

class BlueViewModel(app: Application) : AndroidViewModel(app) {

    private val context get() = getApplication<Application>()
    private val uploader = BlueUploader(app)
    private val api = SecretaryApi(app)
    private val prefs = BluePrefs(app)

    private val _openUrl = Channel<String>(Channel.CONFLATED)
    /** URLs the screen should open in the browser. */
    val openUrl = _openUrl.receiveAsFlow()

    private val _conversations = MutableStateFlow<List<ConvItem>?>(null)
    /** MRU conversations for the chat header's picker; null = not fetched yet (fetches on open). */
    val conversations: StateFlow<List<ConvItem>?> = _conversations.asStateFlow()

    private val _planGroups = MutableStateFlow<List<PlanGroup>?>(null)
    /** Plan drafts grouped by conversation; null = not fetched yet (fetches on open). */
    val planGroups: StateFlow<List<PlanGroup>?> = _planGroups.asStateFlow()

    private val _projects = MutableStateFlow<List<String>?>(null)
    /** Dispatchable project names; null = not fetched yet. */
    val projects: StateFlow<List<String>?> = _projects.asStateFlow()

    private val _backends = MutableStateFlow<AgentBackends?>(null)
    /** Enabled coding-agent backends + the server's default; null = not fetched yet. */
    val backends: StateFlow<AgentBackends?> = _backends.asStateFlow()

    private val _models = MutableStateFlow<Map<String, BackendModels>?>(null)
    /** Model lists per backend; null = not fetched yet (or an older server without the endpoint). */
    val models: StateFlow<Map<String, BackendModels>?> = _models.asStateFlow()

    private val _planPreview = MutableStateFlow<PlanPreview?>(null)
    val planPreview: StateFlow<PlanPreview?> = _planPreview.asStateFlow()

    private val _secretaryModels = MutableStateFlow<Map<String, SecretaryModels>?>(null)
    /**
     * Secretary agents' model lists (`GET /agent/secretary/models`), keyed
     * by agent; null until the picker probe answers — and stays null on
     * directors without the endpoint, so the row's tune icon stays hidden.
     */
    val secretaryModels: StateFlow<Map<String, SecretaryModels>?> = _secretaryModels.asStateFlow()

    fun openWebClient() {
        viewModelScope.launch {
            val url = uploader.webClientUrl()
            if (url != null) {
                _openUrl.send(url)
            } else {
                // A toast, not the notice: the drawer's "Blue Client" jump
                // can fire from a screen that never reads _notice.
                toast(context.getString(R.string.blue_error_prefix, context.getString(R.string.blue_error_web_client)))
            }
        }
    }

    // ---- Chat header: conversations & plan drafts (the web client's drawers) ----

    fun refreshConversations() = viewModelScope.launch {
        try {
            _conversations.value = api.conversations()
        } catch (e: Exception) {
            toast("Could not load conversations: ${e.message}")
        }
    }

    /**
     * A fresh untitled conversation on the sticky agent/model — applied
     * only once the picker probe answered (an older director gets the same
     * bare POST as always). The bus's `conversation_changed` moves the chat.
     */
    fun newConversation() = call("start a conversation") {
        val catalog = _secretaryModels.value
        val supported = !catalog.isNullOrEmpty()
        val agents = catalog?.values?.firstOrNull { it.error == null }?.agents.orEmpty()
        // A sticky agent the server no longer offers drops the pair back
        // to its defaults; a stale sticky model the agent rejected is
        // the server's to refuse.
        val agent = prefs.secretaryAgent.takeIf { supported && it in agents }
        val model = prefs.secretaryModel.takeIf {
            supported && (agent != null || prefs.secretaryAgent == null)
        }
        createConversation(agent, model)
    }

    /**
     * The new-conversation dialog's confirm: [agent]/[model] become the
     * sticky picks (what the one-tap row uses next) and the conversation
     * is created on them. A null [model] leaves the agent's default.
     */
    fun newConversation(agent: String?, model: String?) {
        prefs.secretaryAgent = agent
        prefs.secretaryModel = model
        call("start a conversation") { createConversation(agent, model) }
    }

    /**
     * Coupled: create and activate — the bus's `conversation_changed` moves
     * every coupled client, this phone included. Decoupled: create without
     * activating (`activate:false`, nobody else moves) and pin this phone
     * to the returned ref through the service.
     */
    private suspend fun createConversation(agent: String?, model: String?) {
        if (!decoupled()) {
            api.newConversation(agent, model)
            return
        }
        val ref = parseNewConversationRef(api.newConversation(agent, model, activate = false))
            ?: throw IllegalStateException("the server returned no ref")
        focusService(ref)
    }

    /** True while the phone shows its own pinned conversation (the service's state). */
    private fun decoupled(): Boolean = BlueChat.state.value.focusPinned

    /**
     * The picker's link toggle. [independent] true pins the conversation
     * shown now (no visible move, but speech routing and reconnects use the
     * pin from here on); false couples again — the phone jumps to the
     * server-current conversation.
     */
    fun setIndependent(independent: Boolean) {
        if (!independent) {
            focusService(null)
            return
        }
        val ref = BlueChat.state.value.conversationRef
        if (ref == null) {
            toast("No conversation to keep yet")
            return
        }
        focusService(ref)
    }

    /** The service owns the bus and the chat: it applies (and announces) the focus. */
    private fun focusService(ref: String?) {
        try {
            ContextCompat.startForegroundService(
                context,
                Intent(context, RecordingMediaService::class.java)
                    .setAction(RecordingMediaService.ACTION_FOCUS_CONVERSATION)
                    .putExtra(RecordingMediaService.EXTRA_MODE, ServiceMode.BLUE.name)
                    .putExtra(RecordingMediaService.EXTRA_ORIGIN, TakeOrigin.APP)
                    .apply { if (ref != null) putExtra(RecordingMediaService.EXTRA_CONVERSATION, ref) }
            )
        } catch (e: Exception) {
            EventLog.error("could not change the conversation focus: ${e.message}")
            toast("Could not switch conversation: ${e.message}")
        }
    }

    /** The dialog's prefill: the picks the last confirm stored. */
    fun stickyAgent(): String? = prefs.secretaryAgent
    fun stickyModel(): String? = prefs.secretaryModel

    /**
     * The conversations dropdown's picker probe: fetch the server's
     * default agent's model list (the response carries the whole `agents`
     * list; the dialog fetches another agent's on pick). Silent — a
     * failure just keeps the tune icon hidden.
     */
    fun probeSecretaryModels() = fetchSecretaryModels("", silent = true)

    /**
     * Fetches one secretary agent's models into the cache (no-op when
     * already there). A failed fetch on an already-probed director leaves
     * an error marker so the dialog stops loading.
     */
    fun fetchSecretaryModels(agent: String, silent: Boolean = false) = viewModelScope.launch {
        if (agent.isNotEmpty() && _secretaryModels.value?.containsKey(agent) == true) return@launch
        try {
            val entry = api.secretaryModels(agent)
            _secretaryModels.value = (_secretaryModels.value ?: emptyMap()) + (entry.agent to entry)
        } catch (e: Exception) {
            val current = _secretaryModels.value
            if (current == null) {
                if (!silent) toast("Could not load models: ${e.message}")
            } else if (agent.isNotEmpty()) {
                _secretaryModels.value = current + (agent to SecretaryModels.failed(agent, e.message))
            }
        }
    }

    /**
     * Coupled: asks the server to switch (global resume); the bus's
     * `conversation_changed` moves the chat itself. Decoupled: only this
     * phone moves — the service re-pins it, the server-current stays.
     */
    fun resumeConversation(ref: String) {
        if (decoupled()) focusService(ref) else call("switch conversation") { api.resumeConversation(ref) }
    }

    /**
     * Deletes [ref] and refreshes the picker. Deleting the live one switches
     * first — the bus's `conversation_changed` moves the chat itself.
     */
    fun deleteConversation(ref: String) = call("delete the conversation") {
        api.deleteConversation(ref)
        refreshConversations()
    }

    fun refreshPlans() = viewModelScope.launch {
        try {
            _planGroups.value = api.planGroups()
        } catch (e: Exception) {
            toast("Could not load plans: ${e.message}")
        }
    }

    fun refreshProjects() = viewModelScope.launch {
        try {
            _projects.value = api.projects()
        } catch (_: Exception) {
            // Optional: the plan view falls back to dispatching without a project.
        }
    }

    fun refreshBackends() = viewModelScope.launch {
        try {
            _backends.value = api.agentBackends()
        } catch (_: Exception) {
            // Optional: an older server without the endpoint dispatches with its default.
        }
    }

    fun refreshModels() = viewModelScope.launch {
        try {
            _models.value = api.agentModels()
        } catch (_: Exception) {
            // Optional: without the list the plan view offers no model picker.
        }
    }

    /** Backend last picked for a dispatch to [project]; null = the server's default. */
    fun savedBackendFor(project: String): String? = prefs.dispatchBackend(project)

    /** The plan view reports the pick so the next dispatch to [project] starts on it. */
    fun rememberBackend(project: String, backend: String) = prefs.setDispatchBackend(project, backend)

    /** Opens the draft's full-screen plan view; the content fills in when the fetch lands. */
    fun openPlan(plan: PlanItem) {
        _planPreview.value = PlanPreview(plan, null)
        viewModelScope.launch {
            try {
                _planPreview.value = PlanPreview(plan, api.planContent(plan.name))
            } catch (e: Exception) {
                _planPreview.value = null
                toast("Could not open the plan: ${e.message}")
            }
        }
    }

    fun closePlanPreview() {
        _planPreview.value = null
    }

    /** [model] null = the backend's default. */
    fun dispatchPlan(plan: PlanItem, project: String?, backend: String?, model: String?) = viewModelScope.launch {
        try {
            val result = api.dispatch(plan.path, project, backend, model)
            if (project != null && backend != null) prefs.setDispatchBackend(project, backend)
            _planPreview.value = null
            val used = result.optString("model").takeIf { it.isNotEmpty() && it != "null" } ?: model
            toast("Dispatched ${plan.fileName}" + (used?.let { " · $it" } ?: ""))
            try {
                _planGroups.value = api.planGroups()
            } catch (_: Exception) {
            }
        } catch (e: Exception) {
            toast("Dispatch failed: ${e.message}")
        }
    }

    private fun call(what: String, block: suspend () -> Unit) = viewModelScope.launch {
        try {
            block()
        } catch (e: Exception) {
            toast("Could not $what: ${e.message}")
        }
    }

    private fun toast(text: String) = Toast.makeText(context, text, Toast.LENGTH_SHORT).show()
}
