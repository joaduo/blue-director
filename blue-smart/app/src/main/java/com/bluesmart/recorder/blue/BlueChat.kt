package com.bluesmart.recorder.blue

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import org.json.JSONObject

enum class ChatRole { USER, AGENT, NOTICE, MERGE }

/** Marks on a chat message. */
enum class ChatMark(val label: String) {
    SPOKEN("spoken"),
    UNHEARD("unheard"),
    ERROR("error"),
    INTERRUPTED("interrupted"),
}

data class ChatMessage(
    val id: Long,
    val role: ChatRole,
    val text: String,
    /** Phone time the message arrived (or the server time, corrected, for replays). */
    val at: Long,
    val turnId: String? = null,
    /** user_message source: "blue-smart", "webclient-…", "voice-server". */
    val source: String? = null,
    /** Part of a turn this phone started. */
    val own: Boolean = false,
    /** Who started the take, for our own user messages ("com.garmin…", "app"). */
    val origin: String? = null,
    /** False while agent_chunks are still arriving. */
    val final: Boolean = true,
    /** Index within the turn's reply sequence (the event's `n`), -1 when unknown. */
    val msgIndex: Int = -1,
    /** Server-detected reply language (ISO 639-1) — tap-to-read speaks it in this language. */
    val lang: String? = null,
    val marks: Set<ChatMark> = emptySet(),
    /** Text-only agent message (`quiet: true`): rendered, never spoken. */
    val quiet: Boolean = false,
    /** Waiting in this conversation's server-side prompt queue — it runs when the turn ahead closes. */
    val queued: Boolean = false,
    /** 1-based position in the queue; 0 when the server did not say. */
    val queuePosition: Int = 0,
    /** Stored `merge_offer` records (role MERGE) — the inline merge-to-main bubble payload. */
    val mergeOffer: MergeOffer? = null,
)

/**
 * The work line under the latest bubble while the agent processes: one
 * letter per live journal frame ([letters] like "TCCT"), [startedAt] /
 * [updatedAt] phone time of the segment's first / latest frame. Never a
 * message — it clears at the next reply bubble or the turn's end.
 */
data class AgentProgress(
    val letters: String,
    val startedAt: Long,
    val updatedAt: Long,
)

data class ChatState(
    val messages: List<ChatMessage> = emptyList(),
    /** Agent work in flight in the shown conversation; null while idle. */
    val progress: AgentProgress? = null,
    /** Agent messages that arrived while the chat screen was not open. */
    val unread: Int = 0,
    /** Env the bus is connected to ("dev" / "beta"). */
    val env: String = "",
    /** Secretary conversation these messages belong to. */
    val conversationRef: String? = null,
    /** Its title, when the server reported one. */
    val conversationTitle: String? = null,
    /** The server-current conversation — differs from [conversationRef] only while [focusPinned]. */
    val serverRef: String? = null,
    /** Decoupled: the phone shows its own pinned conversation instead of following the server. */
    val focusPinned: Boolean = false,
)

/**
 * Latest bus messages for the chat screen. Filled by the service while blue
 * mode runs (so it keeps filling with the screen closed); memory only.
 */
object BlueChat {

    const val MAX_MESSAGES = 50

    private val _state = MutableStateFlow(ChatState())
    val state: StateFlow<ChatState> = _state.asStateFlow()

    private var nextId = 1L

    /** A bubble a live `message_end` closed, still waiting for its stored `agent_message` echo. */
    private data class PendingEcho(val bubbleId: Long, val n: Int, val norm: String)

    /** Identity of an `agent_message` rendered with no boundary seen — the live `message_end` may still arrive. */
    private data class EchoKey(val n: Int, val norm: String) {
        fun matches(n: Int, norm: String): Boolean =
            if (n >= 0 && this.n >= 0) this.n == n else this.norm == norm
    }

    /** turn_id → boundary-closed bubbles whose stored echo hasn't landed yet, in order. */
    private val pendingEchoes = HashMap<String?, ArrayDeque<PendingEcho>>()

    /** turn_id → echoes rendered with no boundary seen (a catch-up can race the live boundary). */
    private val earlyEchoes = HashMap<String?, ArrayDeque<EchoKey>>()

    /** True while the chat screen is on screen: nothing counts as unread then. */
    @Volatile var viewing = false

    /**
     * Set by the reply side while blue mode runs: the chat surface
     * opened — the service answers with a socket nudge and a REST gap
     * check, so messages a dead socket missed show up without a prompt.
     */
    @Volatile var onViewed: (() -> Unit)? = null

    fun reset(env: String) {
        pendingEchoes.clear()
        earlyEchoes.clear()
        _state.update { ChatState(env = env) }
    }

    /** Which secretary conversation the messages belong to (null until the first snapshot). */
    fun setConversation(ref: String?, title: String?, serverRef: String? = ref, pinned: Boolean = false) =
        _state.update {
            it.copy(conversationRef = ref, conversationTitle = title, serverRef = serverRef, focusPinned = pinned)
        }

    fun markRead() = _state.update { it.copy(unread = 0) }

    /**
     * A live journal frame of the followed conversation's agent: append
     * its letter to the work line (a fresh line starts when none shows).
     */
    fun progressTick(letter: Char, at: Long) = _state.update { s ->
        val p = s.progress
        s.copy(
            progress = AgentProgress(
                letters = (p?.letters.orEmpty() + letter).takeLast(MAX_PROGRESS_LETTERS),
                startedAt = p?.startedAt ?: at,
                updatedAt = at,
            )
        )
    }

    /** The next dialogue bubble or the turn's end hides the work line. */
    fun clearProgress() = _state.update { it.copy(progress = null) }

    fun addUser(text: String, at: Long, turnId: String?, source: String?, own: Boolean, origin: String?) =
        add(ChatMessage(nextId++, ChatRole.USER, text, at, turnId, source, own, origin))

    fun addNotice(text: String, at: Long, turnId: String? = null, own: Boolean = true) =
        add(ChatMessage(nextId++, ChatRole.NOTICE, text, at, turnId, own = own))

    /**
     * A stored `merge_offer` record — the inline merge-to-main bubble of a
     * successful agent finish. Never unread-counted: it is a record, not a reply.
     */
    fun addMergeOffer(offer: MergeOffer, at: Long): Long {
        val id = nextId++
        add(ChatMessage(id, ChatRole.MERGE, "", at, mergeOffer = offer), countUnread = false)
        return id
    }

    /** Merge-status resolution / merge outcome landing on an offer bubble. */
    fun updateMergeOffer(id: Long, change: (MergeOffer) -> MergeOffer) =
        replace(id) { m -> m.mergeOffer?.let { m.copy(mergeOffer = change(it)) } ?: m }

    /**
     * Rebuilds the queued-prompt bubbles — they always sit at the tail of
     * the list, behind the running conversation. Called with the followed
     * conversation's queue after every change (a `turn_queued`, a drop, a
     * prompt starting, a snapshot, a conversation switch).
     */
    fun setQueued(items: List<QueuedPrompt>, ownOf: (String) -> Boolean) {
        _state.update { s ->
            val kept = s.messages.filterNot { it.queued }
            val bubbles = items.map { p ->
                ChatMessage(
                    nextId++, ChatRole.USER, p.text, p.at, p.turnId, p.source,
                    own = ownOf(p.turnId), queued = true, queuePosition = p.position,
                )
            }
            s.copy(messages = (kept + bubbles).takeLast(MAX_MESSAGES))
        }
    }

    /** A quiet agent message — never streams, always a complete bubble of its own. */
    fun addQuiet(text: String, at: Long, turnId: String?, own: Boolean, n: Int = -1): Long {
        val id = nextId++
        add(ChatMessage(id, ChatRole.AGENT, text, at, turnId, own = own, msgIndex = n, quiet = true))
        return id
    }

    /** Appends a streamed piece to the turn's open reply, opening one if needed. */
    fun appendChunk(turnId: String?, chunk: String, at: Long, own: Boolean) {
        val open = openReply(turnId)
        if (open != null) {
            replace(open.id) { it.copy(text = it.text + chunk) }
        } else {
            add(ChatMessage(nextId++, ChatRole.AGENT, chunk, at, turnId, own = own, final = false), countUnread = false)
        }
    }

    /** A complete reply message: closes the turn's open reply with the full text. Returns its id. */
    fun finishReply(turnId: String?, text: String, at: Long, own: Boolean, n: Int = -1, lang: String? = null): Long {
        // Rendered without a boundary — a live `message_end` for it may
        // still arrive out of a buffered burst; remember it so the
        // boundary reconciles instead of duplicating the bubble.
        earlyEchoes.getOrPut(turnId) { ArrayDeque() }.addLast(EchoKey(n, norm(text)))
        trimEchoState()
        val open = openReply(turnId)
        if (open != null) {
            replace(open.id) {
                it.copy(text = text, final = true, msgIndex = if (n >= 0) n else it.msgIndex, lang = lang)
            }
            if (!viewing) _state.update { it.copy(unread = it.unread + 1) }
            return open.id
        }
        val id = nextId++
        add(ChatMessage(id, ChatRole.AGENT, text, at, turnId, own = own, msgIndex = n, lang = lang))
        return id
    }

    /**
     * A live `message_end` boundary (docs/reference/event-bus.md): the message is
     * complete — close the turn's open bubble with its full text, or add
     * one when the chunks never arrived. Returns the bubble id to speak,
     * or null when the stored echo already rendered the message (its
     * catch-up raced the live boundary): a stray streaming bubble is
     * then dropped instead of duplicated.
     */
    fun closeBoundary(turnId: String?, text: String, n: Int, at: Long, own: Boolean, lang: String? = null): Long? {
        val norm = norm(text)
        earlyEchoes[turnId]?.let { keys ->
            val i = keys.indexOfFirst { it.matches(n, norm) }
            if (i >= 0) {
                keys.removeAt(i)
                dropReply(turnId)
                return null
            }
        }
        val open = openReply(turnId)
        val id = if (open != null) {
            replace(open.id) {
                it.copy(text = text, final = true, msgIndex = if (n >= 0) n else it.msgIndex, lang = lang)
            }
            if (!viewing) _state.update { it.copy(unread = it.unread + 1) }
            open.id
        } else {
            val i = nextId++
            add(ChatMessage(i, ChatRole.AGENT, text, at, turnId, own = own, msgIndex = n, lang = lang))
            i
        }
        pendingEchoes.getOrPut(turnId) { ArrayDeque() }.addLast(PendingEcho(id, n, norm))
        trimEchoState()
        return id
    }

    /**
     * The stored `agent_message` echo of a boundary-closed bubble (same
     * `n`, or same text without one): fills in the authoritative text —
     * never re-renders or re-speaks. Returns the bubble id, null when
     * nothing was waiting for this echo.
     */
    fun confirmReply(turnId: String?, n: Int, text: String): Long? {
        val queue = pendingEchoes[turnId] ?: return null
        val norm = norm(text)
        val i = queue.indexOfFirst { if (n >= 0 && it.n >= 0) it.n == n else it.norm == norm }
        if (i < 0) return null
        val pending = queue.removeAt(i)
        replace(pending.bubbleId) {
            it.copy(text = text, msgIndex = if (n >= 0) n else it.msgIndex)
        }
        return pending.bubbleId
    }

    /**
     * `turn_end` reached: a bubble still streaming can no longer
     * complete — force-close it so nothing hangs as "typing…" (a later
     * reconciled `agent_message` may still fill in its exact text).
     * [interrupted]/[error] only stand in for an empty bubble; the
     * marks land via [markTurn].
     */
    fun endReply(turnId: String?, interrupted: Boolean = false, error: String? = null) {
        pendingEchoes.remove(turnId)
        earlyEchoes.remove(turnId)
        val open = openReply(turnId) ?: return
        replace(open.id) {
            it.copy(
                text = it.text.ifEmpty { error ?: if (interrupted) "(interrupted)" else it.text },
                final = true,
            )
        }
    }

    /** Removes the turn's open streaming bubble — a partial already rendered by its stored echo. */
    fun dropReply(turnId: String?) {
        val open = openReply(turnId) ?: return
        _state.update { s -> s.copy(messages = s.messages.filterNot { it.id == open.id }) }
    }

    fun mark(id: Long, mark: ChatMark) = replace(id) { it.copy(marks = it.marks + mark) }

    /** Marks the turn's last message (e.g. the error of a failed turn). */
    fun markTurn(turnId: String, mark: ChatMark) {
        val last = _state.value.messages.lastOrNull { it.turnId == turnId } ?: return
        mark(last.id, mark)
    }

    fun message(id: Long): ChatMessage? = _state.value.messages.firstOrNull { it.id == id }

    private fun openReply(turnId: String?): ChatMessage? =
        _state.value.messages.lastOrNull { it.role == ChatRole.AGENT && !it.final && it.turnId == turnId }

    /**
     * Inserts by [ChatMessage.at] — not arrival order — so a catch-up or
     * gap-check page lands in position instead of after newer bubbles.
     * Queued prompts own the tail: the sort runs only over the
     * non-queued prefix, and [setQueued] re-pins them after every change.
     */
    private fun add(message: ChatMessage, countUnread: Boolean = message.role == ChatRole.AGENT) =
        _state.update {
            val msgs = it.messages
            val tail = msgs.indexOfFirst { m -> m.queued }.let { i -> if (i < 0) msgs.size else i }
            var idx = 0
            while (idx < tail && msgs[idx].at <= message.at) idx++
            it.copy(
                messages = (msgs.take(idx) + message + msgs.drop(idx)).takeLast(MAX_MESSAGES),
                unread = if (countUnread && !viewing) it.unread + 1 else it.unread,
            )
        }

    private fun replace(id: Long, change: (ChatMessage) -> ChatMessage) = _state.update { state ->
        state.copy(messages = state.messages.map { if (it.id == id) change(it) else it })
    }

    /** Whitespace-insensitive text for pairing a boundary with its stored echo. */
    private fun norm(text: String): String = text.trim().replace(Regex("\\s+"), " ")

    /** Echo bookkeeping is per turn; bound it so a turn that never ends can't grow it forever. */
    private fun trimEchoState() {
        while (pendingEchoes.size > MAX_ECHO_TURNS) pendingEchoes.remove(pendingEchoes.keys.first())
        while (earlyEchoes.size > MAX_ECHO_TURNS) earlyEchoes.remove(earlyEchoes.keys.first())
    }

    /**
     * The work-line letter for one journal `{seq, ts, kind, data}` frame —
     * null when the frame is not agent work (messages, results, terminal
     * frames): those show or end bubbles instead. The alphabet stays
     * small (voice-oriented): T thought · C command · E edit · W web ·
     * R read · P permission wait.
     */
    fun frameLetter(frame: JSONObject): Char? = when (frame.optString("kind")) {
        "thought" -> 'T'
        "permission_request" -> 'P'
        "tool_call" -> toolLetter(frame.optJSONObject("data"))
        else -> null
    }

    /**
     * The letter for a `tool_call` frame. `data.name` is the inference
     * tool name when the backend knows one (Devin/Claude tool ids), else
     * the ACP kind (`execute`, `edit`, `read`, `fetch`, `search`, …) —
     * both vocabularies land in the same buckets; anything unclassified
     * reads as a command.
     */
    private fun toolLetter(data: JSONObject?): Char {
        val name = (data?.optString("name").orEmpty().ifEmpty { data?.optString("title").orEmpty() })
            .lowercase()
        return when {
            name == "think" -> 'T'
            name in EDIT_TOOLS -> 'E'
            name in WEB_TOOLS -> 'W'
            name in READ_TOOLS -> 'R'
            else -> 'C'
        }
    }

    /** File-mutating tools (inference ids and ACP `edit`/`delete`/`move` kinds). */
    private val EDIT_TOOLS = setOf(
        "edit", "write", "multiedit", "notebook_edit", "notebookedit",
        "apply_patch", "str_replace", "delete", "move",
    )

    /** Web tools (inference ids and the ACP `fetch` kind). */
    private val WEB_TOOLS = setOf(
        "web_search", "websearch", "web_fetch", "webfetch", "fetch", "browser",
    )

    /** Read/search tools (inference ids and ACP `read`/`search` kinds). */
    private val READ_TOOLS = setOf(
        "read", "grep", "glob", "find_file_by_name", "search",
        "notebook_read", "notebookread", "read_page_content", "read_subagent",
        "get_output", "list", "ls",
    )

    private const val MAX_PROGRESS_LETTERS = 40
    private const val MAX_ECHO_TURNS = 64
}
