package com.bluesmart.recorder.blue

/** A conversation row of `GET /agent/conversations?recent=1`. */
data class ConvItem(
    val ref: String,
    val title: String?,
    val msgCount: Int,
    /** A turn is running there right now (maybe in the background). */
    val busy: Boolean,
    /** Prompts waiting in its queue. */
    val queued: Int,
    /** The secretary agent serving it; null on rows that predate the choice. */
    val agent: String?,
    /** Its model; null = the agent's default. */
    val model: String?,
)

/** One plan draft inside a [PlanGroup]. */
data class PlanItem(
    /** Path under the server's plans dir — the content key of `GET /plans/{name}`. */
    val name: String,
    /** Repo-relative path — the dispatch target of `POST /dispatch`. */
    val path: String,
    /** File mtime, ISO seconds as the server reports it. */
    val modified: String,
    /** Lifecycle state of its dispatch ("error", "interrupted", …); null = never dispatched. */
    val dispatchState: String?,
    val dispatchDone: Boolean,
) {
    /** Display name: the draft's file name. */
    val fileName: String get() = path.substringAfterLast('/')

    /** `YYYY-MM-DD HH:mm` — the mtime shortened for a menu row. */
    val modifiedShort: String get() = modified.replace('T', ' ').take(16)
}

/** A plan-draft group of `GET /agent/plans`: one conversation's dir or an unscoped bucket. */
data class PlanGroup(
    val label: String,
    /** True for the group of the conversation the server is on. */
    val current: Boolean,
    /** The owning conversation's ref; null for unscoped/archive dirs. */
    val ref: String?,
    val plans: List<PlanItem>,
)

/** `GET /agent/agents/backends`: enabled coding-agent backends + the runtime default. */
data class AgentBackends(
    val enabled: List<String>,
    /** The server's runtime default; null when it reports none. */
    val default: String?,
)

/** One selectable model of a coding-agent backend (`GET /agent/agents/models`). */
data class AgentModel(
    /** What `POST /dispatch`'s `model` takes. */
    val value: String,
    /** Display name; the value when the server sends none. */
    val name: String,
)

/** A backend's model list as `GET /agent/agents/models` reports it. */
data class BackendModels(
    val models: List<AgentModel>,
    /** The backend's default model value when known. */
    val default: String?,
    /** The backend can switch a live session's model without reconnecting. */
    val liveSwitch: Boolean,
    /** Why the list is empty/partial (backend unreachable, …); null = fine. */
    val error: String?,
) {
    /** Display name of [value] — the list's name, else the raw value. */
    fun label(value: String): String = models.firstOrNull { it.value == value }?.name ?: value
}

/**
 * A secretary agent's model list as `GET /agent/secretary/models?agent=`
 * reports it: the sidecar's `{models, default}` plus the choosable
 * `agents` and the configured `defaultAgent`/`defaultModel` (the same in
 * every response). [error] marks a failed fetch — a marker entry so the
 * dialog leaves its loading row; its `agents` is empty.
 */
data class SecretaryModels(
    /** The agent the list belongs to (the server's resolved name). */
    val agent: String,
    val models: List<AgentModel>,
    /** The agent's own default model value when known. */
    val default: String?,
    /** Every choosable secretary agent. */
    val agents: List<String>,
    /** The server's configured default agent/model for new conversations. */
    val defaultAgent: String?,
    val defaultModel: String?,
    /** Why the list is unusable (fetch failed); null = fine. */
    val error: String? = null,
) {
    /** Display name of [value] — the list's name, else the raw value. */
    fun label(value: String): String = models.firstOrNull { it.value == value }?.name ?: value

    companion object {
        /** A fetch-failure marker for [agent] — the dialog shows [error], not a spinner. */
        fun failed(agent: String, error: String?) = SecretaryModels(
            agent = agent,
            models = emptyList(),
            default = null,
            agents = emptyList(),
            defaultAgent = null,
            defaultModel = null,
            error = error ?: "unavailable",
        )
    }
}
