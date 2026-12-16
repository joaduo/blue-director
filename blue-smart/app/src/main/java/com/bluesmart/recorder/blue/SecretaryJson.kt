package com.bluesmart.recorder.blue

import org.json.JSONObject

// ---- Response parsing and request bodies (pure; unit-tested) ----

internal fun parseConversations(json: JSONObject): List<ConvItem> {
    val arr = json.optJSONArray("conversations") ?: return emptyList()
    return (0 until arr.length()).mapNotNull { i ->
        val c = arr.optJSONObject(i) ?: return@mapNotNull null
        val ref = c.optString("ref").ifEmpty { null } ?: return@mapNotNull null
        ConvItem(
            ref = ref,
            title = c.optString("title").ifEmpty { null },
            msgCount = c.optInt("msg_count"),
            busy = c.optBoolean("busy"),
            queued = c.optInt("queued"),
            agent = c.optNullableString("agent"),
            model = c.optNullableString("model"),
        )
    }
}

internal fun parsePlanGroups(json: JSONObject): List<PlanGroup> {
    val arr = json.optJSONArray("groups") ?: return emptyList()
    return (0 until arr.length()).mapNotNull { gi ->
        val g = arr.optJSONObject(gi) ?: return@mapNotNull null
        val plans = g.optJSONArray("plans")?.let { list ->
            (0 until list.length()).mapNotNull { pi ->
                val p = list.optJSONObject(pi) ?: return@mapNotNull null
                val dispatch = p.optJSONObject("dispatch")
                PlanItem(
                    name = p.optString("name"),
                    path = p.optString("path"),
                    modified = p.optString("modified"),
                    dispatchState = dispatch?.optString("state")?.ifEmpty { null },
                    dispatchDone = dispatch?.optBoolean("done") ?: false,
                )
            }
        } ?: emptyList()
        PlanGroup(
            label = g.optString("label"),
            current = g.optBoolean("current"),
            ref = g.optNullableString("ref"),
            plans = plans,
        )
    }
}

internal fun parseBackends(json: JSONObject): AgentBackends {
    val arr = json.optJSONArray("enabled")
    val enabled = arr?.let { list ->
        (0 until list.length()).mapNotNull { i -> list.optString(i).ifEmpty { null } }
    } ?: emptyList()
    return AgentBackends(enabled = enabled, default = json.optString("default").ifEmpty { null })
}

internal fun parseAgentModels(json: JSONObject): Map<String, BackendModels> {
    val obj = json.optJSONObject("models") ?: return emptyMap()
    return obj.keys().asSequence().mapNotNull { backend ->
        val b = obj.optJSONObject(backend) ?: return@mapNotNull null
        val list = b.optJSONArray("models")
        val models = list?.let { arr ->
            (0 until arr.length()).mapNotNull { i ->
                val m = arr.optJSONObject(i) ?: return@mapNotNull null
                val value = m.optString("value").ifEmpty { null } ?: return@mapNotNull null
                AgentModel(value = value, name = m.optString("name").ifEmpty { value })
            }
        } ?: emptyList()
        backend to BackendModels(
            models = models,
            default = b.optNullableString("default"),
            liveSwitch = b.optBoolean("live_switch"),
            error = b.optNullableString("error"),
        )
    }.toMap()
}

internal fun parseSecretaryModels(json: JSONObject): SecretaryModels {
    val models = json.optJSONArray("models")?.let { arr ->
        (0 until arr.length()).mapNotNull { i ->
            val m = arr.optJSONObject(i) ?: return@mapNotNull null
            val value = m.optString("value").ifEmpty { null } ?: return@mapNotNull null
            AgentModel(value = value, name = m.optString("name").ifEmpty { value })
        }
    } ?: emptyList()
    val agents = json.optJSONArray("agents")?.let { arr ->
        (0 until arr.length()).mapNotNull { i -> arr.optString(i).ifEmpty { null } }
    } ?: emptyList()
    return SecretaryModels(
        agent = json.optString("agent"),
        models = models,
        default = json.optNullableString("default"),
        agents = agents,
        defaultAgent = json.optNullableString("default_agent"),
        defaultModel = json.optNullableString("default_model"),
    )
}

/**
 * `POST /conversations/new`'s body; optional fields are left out when
 * null/blank, and `activate` only when false (the server's default is
 * true — the coupled path stays the bare POST).
 */
internal fun newConversationBody(agent: String?, model: String?, activate: Boolean = true): JSONObject {
    val body = JSONObject()
    agent?.takeIf { it.isNotBlank() }?.let { body.put("agent", it) }
    model?.takeIf { it.isNotBlank() }?.let { body.put("model", it) }
    if (!activate) body.put("activate", false)
    return body
}

/** The created conversation's ref from `POST /conversations/new`'s answer; null when missing. */
internal fun parseNewConversationRef(json: JSONObject): String? = json.optNullableString("ref")

/** `POST /dispatch`'s body; optional fields are left out when null. */
internal fun dispatchBody(path: String, project: String?, backend: String?, model: String?): JSONObject {
    val body = JSONObject().put("plan_path", path)
    project?.let { body.put("project", it) }
    backend?.let { body.put("agent", it) }
    model?.takeIf { it.isNotEmpty() }?.let { body.put("model", it) }
    return body
}

/**
 * A failed dispatch's text. FastAPI wraps it as `{"detail": …}` — a plain
 * string, or an object (`project_busy`, `invalid_model` with its `valid`
 * list, …) whose `message`/`error` wins; a bare `{"error", "message"}`
 * body works too.
 */
internal fun dispatchErrorMessage(code: Int, body: String): String {
    val json = runCatching { JSONObject(body) }.getOrNull() ?: return "HTTP $code"
    val detail = json.opt("detail")
    val obj = detail as? JSONObject ?: json
    (detail as? String)?.ifEmpty { null }?.let { return it }
    obj.optNullableString("message")?.let { return it }
    // Checkout/session gate refusals carry {"code": …, "reason": …}.
    obj.optNullableString("reason")?.let { return it }
    val error = obj.optNullableString("error")
        ?: obj.optNullableString("code")
        ?: return "HTTP $code"
    val valid = obj.optJSONArray("valid")
    return if (error == "invalid_model" && valid != null) {
        "invalid model; valid: " + (0 until valid.length()).joinToString(", ") { valid.optString(it) }
    } else {
        error
    }
}

/** [key]'s string, null when absent, JSON null or empty. */
private fun JSONObject.optNullableString(key: String): String? =
    if (isNull(key)) null else optString(key).ifEmpty { null }
