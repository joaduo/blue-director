package com.bluesmart.recorder.blue

import android.content.Context
import android.net.Uri
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.IOException

/**
 * The chat screen's `/agent` calls: switching conversations and browsing
 * or dispatching plan drafts — the web client's drawers over REST. The
 * socket still carries the `conversation_changed` that moves the chat
 * itself; these calls only ask the server to switch.
 *
 * Response types live in [SecretaryModels]; the parsers and request-body
 * builders it calls are the pure top-level helpers of `SecretaryJson.kt`.
 */
class SecretaryApi(context: Context) {

    private val prefs = BluePrefs(context)
    private val base get() = prefs.baseUrl

    /** MRU conversations across all days — the chat header's picker. */
    suspend fun conversations(): List<ConvItem> = io {
        parseConversations(getJson("$base/agent/conversations?recent=1"))
    }

    /**
     * A fresh untitled conversation on [agent]/[model]; the bus's
     * `conversation_changed` moves the chat. Omitted keys keep the server
     * defaults, so an older director answers the bare POST as before.
     * [activate] false (a decoupled phone) creates it without switching
     * the server-current conversation — no `conversation_changed`; the
     * caller pins the returned ref ([parseNewConversationRef]).
     */
    suspend fun newConversation(agent: String? = null, model: String? = null, activate: Boolean = true) = io {
        postJson("$base/agent/conversations/new", newConversationBody(agent, model, activate))
    }

    /**
     * `GET /agent/conversations/{ref}/identity` — [ref]'s title and binding
     * without switching to it. Its `conversation_version` is the
     * server-current epoch, not [ref]'s — never a staleness signal for a pin.
     */
    suspend fun conversationIdentity(ref: String): JSONObject = io {
        getJson("$base/agent/conversations/${Uri.encode(ref)}/identity")
    }

    /**
     * `GET /agent/secretary/models?agent=` — the models a secretary agent
     * offers plus the choosable agents and the configured defaults. Blank
     * [agent] asks for the server's default agent. 400 `unsupported_backend`
     * / 404 on directors without the endpoint — callers degrade silently.
     */
    suspend fun secretaryModels(agent: String): SecretaryModels = io {
        val query = if (agent.isBlank()) "" else "?agent=${Uri.encode(agent)}"
        parseSecretaryModels(getJson("$base/agent/secretary/models$query"))
    }

    /** Switch the secretary to [ref]; the bus's `conversation_changed` moves the chat. */
    suspend fun resumeConversation(ref: String) = io {
        postJson("$base/agent/conversations/resume", JSONObject().put("ref", ref))
    }

    /**
     * `DELETE /agent/conversations/{ref}` — deleting the live one switches
     * first (next MRU or a new untitled); the bus's `conversation_changed`
     * moves the chat. 409 while a turn runs or prompts are queued there.
     */
    suspend fun deleteConversation(ref: String) = io {
        requestJson {
            Http.delete(
                "$base/agent/conversations/${Uri.encode(ref)}",
                READ_TIMEOUT_MS,
                auth = prefs.authHeader(),
            )
        }
    }

    /** Plan drafts grouped by conversation (`GET /agent/plans`). */
    suspend fun planGroups(): List<PlanGroup> = io {
        parsePlanGroups(getJson("$base/agent/plans"))
    }

    /** Raw markdown of a plan draft; [name] is its plans-dir-relative path. */
    suspend fun planContent(name: String): String = io {
        val encoded = name.split("/").joinToString("/") { Uri.encode(it) }
        getJson("$base/agent/plans/$encoded").optString("content")
    }

    /** Dispatchable project names (`GET /agent/projects`). */
    suspend fun projects(): List<String> = io {
        val arr = getJson("$base/agent/projects").optJSONArray("projects") ?: return@io emptyList()
        (0 until arr.length()).mapNotNull { i ->
            arr.optJSONObject(i)?.optString("name")?.ifEmpty { null }
        }
    }

    /** Enabled coding-agent backends + the server's default (`GET /agent/agents/backends`). */
    suspend fun agentBackends(): AgentBackends = io {
        parseBackends(getJson("$base/agent/agents/backends"))
    }

    /** Per-backend model lists (`GET /agent/agents/models`), keyed by backend name. */
    suspend fun agentModels(): Map<String, BackendModels> = io {
        parseAgentModels(getJson("$base/agent/agents/models"))
    }

    /**
     * `POST /agent/dispatch` — sends the draft to the coding agent and
     * returns the server's answer (`blue_id`, `checkout`, …). [model] null
     * leaves the backend's default. A non-2xx body's message (see
     * [dispatchErrorMessage]) becomes the exception's text.
     */
    suspend fun dispatch(path: String, project: String?, backend: String?, model: String? = null): JSONObject = io {
        val r = Http.post(
            "$base/agent/dispatch",
            dispatchBody(path, project, backend, model).toString().toByteArray(Charsets.UTF_8),
            "application/json",
            DISPATCH_READ_TIMEOUT_MS,
            auth = prefs.authHeader(),
        )
        if (r.code !in 200..299) throw IOException(dispatchErrorMessage(r.code, r.body))
        JSONObject(r.body.ifEmpty { "{}" })
    }

    /**
     * `POST /agent/agents/sessions/{ref}/merge` — the agent-finish "merge
     * to main": the session's project and checkout resolve server-side.
     * [ref] is the `blue_id` (or dispatch id). A refusal (404 unknown
     * session; 409 busy/failed/interrupted or a checkout-gate error)
     * rides the thrown [IOException]'s message.
     */
    suspend fun mergeSession(ref: String): JSONObject = io {
        val r = Http.post(
            "$base/agent/agents/sessions/${Uri.encode(ref)}/merge",
            "{}".toByteArray(Charsets.UTF_8),
            "application/json",
            READ_TIMEOUT_MS,
            auth = prefs.authHeader(),
        )
        if (r.code !in 200..299) throw IOException(dispatchErrorMessage(r.code, r.body))
        JSONObject(r.body.ifEmpty { "{}" })
    }

    /**
     * `GET /agent/agents/sessions/{ref}/merge-status` — the live status of
     * a stored `merge_offer`: `{status: pending|merged|gone|error|expired|
     * unknown, detail?}`, derived on read (never stored). [offerId] is the
     * offer event's id — its timestamp supplies the age the expiry check
     * needs; pass 0 when unknown.
     */
    suspend fun mergeStatus(ref: String, offerId: Long): JSONObject = io {
        getJson(
            "$base/agent/agents/sessions/${Uri.encode(ref)}/merge-status" +
                if (offerId > 0) "?offer_id=$offerId" else "",
        )
    }

    private suspend fun <T> io(block: () -> T): T = withContext(Dispatchers.IO) {
        if (base.isEmpty()) throw IOException("no server URL configured")
        block()
    }

    @Throws(IOException::class)
    private fun getJson(url: String): JSONObject =
        requestJson { Http.get(url, READ_TIMEOUT_MS, auth = prefs.authHeader()) }

    @Throws(IOException::class)
    private fun postJson(url: String, body: JSONObject): JSONObject =
        requestJson {
            Http.post(
                url, body.toString().toByteArray(Charsets.UTF_8),
                "application/json", READ_TIMEOUT_MS,
                auth = prefs.authHeader(),
            )
        }

    @Throws(IOException::class)
    private fun requestJson(call: () -> Http.Response): JSONObject {
        val r = call()
        if (r.code !in 200..299) throw IOException(errorMessage(r.code, r.body))
        return JSONObject(r.body.ifEmpty { "{}" })
    }

    /** A FastAPI error's `detail`/`message`/`error` string when the body has one. */
    private fun errorMessage(code: Int, body: String): String {
        val json = runCatching { JSONObject(body) }.getOrNull()
        val detail = json?.let { it.opt("detail") ?: it.opt("message") ?: it.opt("error") }
        return (detail as? String)?.ifEmpty { null } ?: "HTTP $code: ${body.take(200)}"
    }

    private companion object {
        const val READ_TIMEOUT_MS = 10_000
        /** Spawning the agent session can take a moment. */
        const val DISPATCH_READ_TIMEOUT_MS = 60_000
    }
}
