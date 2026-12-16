package com.bluesmart.recorder.blue

import org.json.JSONObject

/** A prompt waiting in a conversation's server-side queue (`turn_queued` / hello_ack `queued`). */
data class QueuedPrompt(
    val turnId: String,
    /** Conversation holding the prompt; null only on a server that stamps none. */
    val ref: String?,
    val text: String,
    val source: String?,
    val sourceKind: String,
    /** 1-based position in the queue; 0 when the server did not say. */
    val position: Int = 0,
    /** Phone time the prompt was queued (for the bubble's timestamp). */
    val at: Long,
)

/**
 * The server-side prompt queues of every conversation (docs/reference/event-bus.md
 * §10), mirrored from `turn_queued` / `turn_unqueued` live events and the
 * hello_ack `queued` snapshot. A prompt leaves the map when its turn
 * starts (`speech_assign` / `user_message`), it is dropped, or it
 * folds into a batch turn (`turn_end {merged}`) — not when the
 * conversation on screen changes, so a queue keeps rendering after
 * switching back to its conversation.
 */
class PromptQueue {

    private val byRef = LinkedHashMap<String?, MutableList<QueuedPrompt>>()

    /** Queued prompts of [ref], in order. */
    fun forRef(ref: String?): List<QueuedPrompt> = byRef[ref].orEmpty()

    /** Every queued turn id, across conversations. */
    fun turnIds(): Set<String> = byRef.values.flatMapTo(HashSet()) { list -> list.map { it.turnId } }

    /** The entry of [turnId] anywhere in the map; null when it is not waiting. */
    fun find(turnId: String?): QueuedPrompt? =
        turnId?.let { id -> byRef.values.firstNotNullOfOrNull { list -> list.firstOrNull { it.turnId == id } } }

    /** A `turn_queued`: appended at the end, or moved there when the turn id was already waiting. */
    fun add(prompt: QueuedPrompt) {
        remove(prompt.turnId)
        byRef.getOrPut(prompt.ref) { mutableListOf() } += prompt
    }

    /** The prompt left its queue — dropped, or its turn started. Returns it when known. */
    fun remove(turnId: String?): QueuedPrompt? {
        if (turnId == null) return null
        val it = byRef.entries.iterator()
        while (it.hasNext()) {
            val list = it.next().value
            val i = list.indexOfFirst { p -> p.turnId == turnId }
            if (i >= 0) {
                val removed = list.removeAt(i)
                if (list.isEmpty()) it.remove()
                return removed
            }
        }
        return null
    }

    /**
     * hello_ack's `queued` map ({ref: [item, …]}) replaces everything —
     * it is authoritative. `queued_at` arrives in server UTC ms and is
     * shifted to phone time by [clockOffset] (server − phone), like the
     * event ids.
     */
    fun applySnapshot(json: JSONObject?, clockOffset: Long = 0) {
        byRef.clear()
        if (json == null) return
        for (ref in json.keys()) {
            val arr = json.optJSONArray(ref) ?: continue
            val list = byRef.getOrPut(ref) { mutableListOf() }
            for (i in 0 until arr.length()) {
                val item = arr.optJSONObject(i) ?: continue
                val turnId = item.optString("turn_id").ifEmpty { null } ?: continue
                list += QueuedPrompt(
                    turnId = turnId,
                    ref = ref,
                    text = item.optString("text"),
                    source = item.optString("source").ifEmpty { null },
                    sourceKind = item.optString("source_kind").ifEmpty { "user" },
                    position = i + 1,
                    at = item.optLong("queued_at") - clockOffset,
                )
            }
        }
    }

    fun clear() = byRef.clear()
}
