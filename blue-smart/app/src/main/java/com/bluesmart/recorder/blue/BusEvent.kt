package com.bluesmart.recorder.blue

import org.json.JSONObject

/** One event from the secretary's bus (docs/reference/event-bus.md). */
class BusEvent(val json: JSONObject) {

    val type: String = json.optString("type")

    /** `utc_ms × 1000 + n`: ordering, dedup and REST ranges in one number. */
    val id: Long? = if (json.has("id")) json.optLong("id") else null

    /** UTC milliseconds the server emitted the event at (from [id]). */
    val idMillis: Long? = id?.let { it / 1000 }

    /** Conversation the event belongs to (stored kinds). */
    val ref: String? = json.optString("ref").ifEmpty { null }

    val turnId: String? = json.optString("turn_id").ifEmpty { null }

    val text: String = json.optString("text")

    val source: String? = json.optString("source").ifEmpty { null }

    /** "user" or "automation". */
    val sourceKind: String = json.optString("source_kind").ifEmpty { "user" }

    /** Index of the message within its turn's reply sequence; -1 when the event carries none. */
    val msgIndex: Int = json.optInt("n", -1)

    /** Reply language detected server-side (ISO 639-1, `und` = undetermined); null when absent. */
    val lang: String? = json.optString("lang").ifEmpty { null }

    /**
     * Body of a quiet (text-only, never spoken) agent message: null when the
     * message is a normal one, "" for a bare `__QUIET__` sentinel (render
     * nothing). The server strips the token and flags `quiet: true`
     * (docs/reference/event-bus.md, "Message directives"); the raw literal is also
     * recognized as defense in depth against an older server leaking it.
     */
    val quietText: String?
        get() {
            val t = text.trimStart()
            if (t.startsWith(QUIET_TOKEN)) return t.removePrefix(QUIET_TOKEN).trim()
            return if (json.optBoolean("quiet", false)) text else null
        }

    val stored: Boolean get() = type in STORED_KINDS

    fun string(key: String): String? = json.optString(key).ifEmpty { null }

    /** [key]'s string, null when absent, empty or JSON null (`optString` reads that as "null"). */
    fun nullableString(key: String): String? = if (json.isNull(key)) null else string(key)

    override fun toString() = "$type#${id ?: "-"}${turnId?.let { " turn $it" } ?: ""}"

    companion object {
        /** Mirrors `bluedirector/directives.py` QUIET. */
        const val QUIET_TOKEN = "__QUIET__"

        /** Kinds that belong to a conversation's history. */
        val STORED_KINDS = setOf(
            "user_message", "event_message", "agent_message", "turn_end",
            "tool_call", "tool_result", "journal", "notice", "merge_offer",
        )

        /** Kinds the phone's chat shows. */
        val CHAT_KINDS = listOf(
            "user_message", "event_message", "agent_message", "turn_end", "notice", "merge_offer",
        )

        fun parse(raw: String): BusEvent? = try {
            BusEvent(JSONObject(raw))
        } catch (e: Exception) {
            null
        }
    }
}
