package com.bluesmart.recorder.blue

/**
 * Which secretary conversation the phone is following (docs/reference/event-bus.md).
 * Two refs are tracked: the **server-current** one (identity from
 * `hello_ack`, `conversation_changed` and `GET /agent/session`) and an
 * optional **pinned focus** — the phone's own pick while it is decoupled.
 * The shown conversation ([ref]) is `pinned ?: serverRef`.
 *
 * Coupled (no pin): a bus event naming a different ref means the live
 * switch was missed — the state goes stale until a session fetch
 * revalidates. Decoupled: foreign refs are ordinary background traffic,
 * never stale; server-side switches only update [serverRef]. Pure state;
 * the HTTP fetches and page loads stay in BlueReplies.
 */
class ConversationSync {

    /** The server-current conversation; null until the first snapshot. */
    var serverRef: String? = null
        private set

    private var serverTitle: String? = null

    /** The phone's own pick while decoupled; null = coupled (follow [serverRef]). Read by the bus hello thread. */
    @Volatile
    var pinned: String? = null
        private set

    private var pinnedTitle: String? = null

    /**
     * Just coupled ([couple]): the phone keeps showing its former pin until
     * the server answers — it may lead (the global conversation moves
     * there, docs/reference/event-bus.md §11) or the phone follows the server. Cleared
     * by the next [apply].
     */
    private var holding: String? = null

    private var holdingTitle: String? = null

    /** True while the phone shows its pinned conversation instead of following the server. */
    val decoupled: Boolean get() = pinned != null

    /** Conversation shown: the pinned one, else the server-current one. */
    val ref: String? get() = pinned ?: holding ?: serverRef

    /** Its title, when known. */
    val title: String? get() = when {
        pinned != null -> pinnedTitle
        holding != null -> holdingTitle
        else -> serverTitle
    }

    /**
     * Server epoch of the SERVER-CURRENT conversation (bumps per new/resume);
     * -1 until known. Not a staleness signal for a pinned focus.
     */
    var version: Long = -1
        private set

    /** Something hinted the server moved on; a session fetch resolves it (coupled only). */
    var stale: Boolean = false
        private set

    /**
     * Server-current identity from `conversation_changed` or
     * `GET /agent/session` ([force] for `hello_ack`, authoritative after a
     * reconnect — the version can legitimately step back across a server
     * restart). An older [version] naming a different ref is a stale
     * snapshot: it marks the state stale (coupled) instead of switching
     * back. Returns true when the SHOWN conversation changed — never while
     * decoupled.
     */
    @Synchronized
    fun apply(ref: String?, title: String?, version: Long, force: Boolean = false): Boolean {
        if (!force && ref != serverRef && version >= 0 && this.version >= 0 && version < this.version) {
            if (!decoupled) stale = true
            return false
        }
        stale = false
        if (version >= 0) this.version = version
        val before = this.ref
        if (ref == serverRef) {
            if (title != null) serverTitle = title
            if (title != null && ref != null && ref == pinned) pinnedTitle = title
        } else {
            serverRef = ref
            serverTitle = title
        }
        holding = null
        holdingTitle = null
        return !decoupled && before != this.ref
    }

    /**
     * Decouple onto [ref] (the user picked it, a restore, or a fallback):
     * the shown conversation is [ref] regardless of later server switches.
     * Returns true when the shown conversation changed.
     */
    @Synchronized
    fun pin(ref: String, title: String? = null): Boolean {
        val before = this.ref
        if (ref != pinned) {
            pinned = ref
            pinnedTitle = title ?: serverTitle.takeIf { ref == serverRef }
        } else if (title != null) {
            pinnedTitle = title
        }
        holding = null
        holdingTitle = null
        stale = false
        return before != this.ref
    }

    /** Couple again: follow [serverRef]. Returns true when the shown conversation changed. */
    @Synchronized
    fun unpin(): Boolean {
        val before = ref
        pinned = null
        pinnedTitle = null
        holding = null
        holdingTitle = null
        return before != ref
    }

    /**
     * The user couples again: drop the pin but keep showing it until the
     * server answers (the next [apply] — `conversation_changed` when this
     * phone leads, else `GET /agent/session`). Returns the shown ref, the
     * focus message's `current`.
     */
    @Synchronized
    fun couple(): String? {
        val shown = ref
        if (pinned != null && pinned != serverRef) {
            holding = pinned
            holdingTitle = pinnedTitle
        }
        pinned = null
        pinnedTitle = null
        return shown
    }

    /**
     * A tool call in [fromRef] created or resumed [toRef]
     * (`conversation_created` / `conversation_changed` with `from_ref`):
     * true when this phone is decoupled on [fromRef] — the user's current
     * conversation moved, so the pin follows. Coupled phones already follow
     * the global switch.
     */
    @Synchronized
    fun follows(fromRef: String?, toRef: String?): Boolean =
        decoupled && fromRef != null && toRef != null && fromRef == pinned && toRef != pinned

    /**
     * A `focus_directive` addressed to this phone arrived: the tool's
     * create/resume was isolated to it — the global conversation did
     * not move (docs/reference/event-bus.md §11). Returns [ref] when the pin
     * should move there (still decoupled, a different ref), null to
     * ignore the directive — the caller re-pins through [pin] and
     * re-announces the focus like a [follows] move.
     */
    @Synchronized
    fun directiveTarget(ref: String?): String? =
        if (decoupled && ref != null && ref != pinned) ref else null

    /**
     * `conversation_titled` (any rename: REST or the secretary's
     * `rename_conversation` tool):
     * applies [title] only when [eventRef] is the tracked conversation —
     * a rename elsewhere is not a missed switch. Returns true when the
     * shown title changed.
     */
    @Synchronized
    fun retitle(eventRef: String?, title: String?): Boolean {
        if (eventRef == null || title.isNullOrEmpty()) return false
        val before = this.title
        if (eventRef == serverRef) serverTitle = title
        if (eventRef == pinned) pinnedTitle = title
        if (eventRef == holding) holdingTitle = title
        return eventRef == ref && before != title
    }

    /**
     * A bus event named [eventRef] (a stored kind, or a `speech_assign`
     * stamped with the active ref): true when it belongs to the tracked
     * conversation — or none is tracked yet. Coupled, a foreign ref means
     * the live switch was missed: mark stale so a `GET /agent/session`
     * revalidates. Decoupled, it is just another conversation's traffic.
     */
    @Synchronized
    fun owns(eventRef: String?): Boolean {
        if (eventRef == null || ref == null || eventRef == ref) return true
        if (!decoupled) stale = true
        return false
    }

    /** Turns running in another conversation (turn_id → its ref). */
    private val backgroundTurns = LinkedHashMap<String, String>()

    /**
     * A turn this phone pinned to another conversation at send time — known
     * to run there before any `speech_assign` names it (a queued prompt
     * still waiting does the same once it starts): its events count as
     * background from the start, not as a missed switch.
     */
    @Synchronized
    fun trackBackground(turnId: String, eventRef: String?) {
        if (eventRef == null || eventRef == ref) return
        backgroundTurns[turnId] = eventRef
        while (backgroundTurns.size > MAX_BACKGROUND_TURNS) {
            backgroundTurns.remove(backgroundTurns.keys.first())
        }
    }

    /**
     * Whether an event belongs to a turn running in a background
     * conversation (docs/reference/event-bus.md §10): not shown, not spoken, and
     * not a missed switch. A `speech_assign` naming another ref at the
     * version we follow (not a newer one — that is a missed switch)
     * registers its turn; decoupled, any foreign assign does (a server
     * switch never moves a pinned phone). The turn's stored events are
     * recognized until its `turn_end`.
     */
    @Synchronized
    fun background(type: String, turnId: String?, eventRef: String?, eventVersion: Long): Boolean {
        val shown = ref
        if (turnId == null || eventRef == null || shown == null || eventRef == shown) return false
        if (type == "speech_assign") {
            if (!decoupled && (eventVersion < 0 || version < 0 || eventVersion > version)) return false
            backgroundTurns[turnId] = eventRef
            while (backgroundTurns.size > MAX_BACKGROUND_TURNS) {
                backgroundTurns.remove(backgroundTurns.keys.first())
            }
            return true
        }
        if (backgroundTurns[turnId] != eventRef) return false
        if (type == "turn_end") backgroundTurns.remove(turnId)
        return true
    }

    /**
     * Drop identity (server/env changed): the next snapshot fills it in.
     * The pin goes too — the caller restores the new env's own pin.
     */
    @Synchronized
    fun reset() {
        serverRef = null
        serverTitle = null
        pinned = null
        pinnedTitle = null
        holding = null
        holdingTitle = null
        version = -1
        stale = false
        backgroundTurns.clear()
    }

    private companion object {
        const val MAX_BACKGROUND_TURNS = 64
    }
}
