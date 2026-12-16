package com.bluesmart.recorder.blue

import android.net.Uri
import android.os.SystemClock
import com.bluesmart.recorder.log.EventLog
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.IOException

/**
 * The conversation-sync half of [BlueReplies]: the followed-conversation
 * state ([sync]), the server-side prompt queues ([queuedPrompts]), the
 * snapshot/catch-up (`hello_ack` → REST fetch → buffered live events),
 * the debounced `GET /agent/session` resync, and the queue bookkeeping of
 * `turn_queued`/`turn_unqueued`. Everything that renders or speaks goes
 * back through [Host].
 */
internal class ReplySync(
    private val scope: CoroutineScope,
    private val tracker: TurnTracker,
    private val host: Host,
    private val baseUrl: () -> String,
    private val authHeader: () -> String?,
    private val now: (BusEvent) -> Long,
) {

    /** The chat/speech side the sync state acts on — [BlueReplies]. */
    interface Host {
        /** Mirror the shown / server-current / pinned identity into the chat state. */
        fun publishConversation()

        /** The shown conversation changed — clear chat-side state and tell the service. */
        fun conversationSwitched()

        /** Render a stored event once and act on it for our turns. */
        fun applyStored(event: BusEvent, live: Boolean, catchUp: Boolean)

        /** The followed conversation's queue, re-rendered as chat bubbles. */
        fun syncQueuedBubbles()

        /** Mirrors "a turn of ours runs" into the shared state. */
        fun syncTurnRunning()

        /** A live event — or one the catch-up had buffered — through the full switch. */
        fun onLive(event: BusEvent)

        /** hello_ack's clock offset (server minus phone) and server-side mute flag. */
        fun snapshotMeta(clockOffset: Long, muted: Boolean)

        /** The catch-up cursor — the last stored event id applied. */
        fun lastEventId(): Long

        /** Turns still open per the snapshot: close the lost ones and tell the user. */
        fun catchUpDone(open: Set<String>)

        /** A queued prompt's held last-reply is gone — it never runs. */
        fun heldReplyGone(turnId: String?)

        /** The REST gap check found events the socket never delivered — reconnect it. */
        fun gapDetected()
    }

    /** The `speech_assign` (or open_turns snapshot) of a turn — target/source for the reply policy. */
    data class Assignment(val target: String, val source: String?, val sourceKind: String)

    /** Conversation shown — server-current, pinned focus, staleness (docs/reference/event-bus.md). */
    val sync = ConversationSync()

    /** Server-side prompt queues of every conversation — rendered for the followed one. */
    val queuedPrompts = PromptQueue()

    /** Turns seen starting live (or open in the snapshot): only their chunks render. */
    val liveTurns = HashSet<String>()

    /** The speech_assign of every open turn. */
    val assignments = HashMap<String, Assignment>()

    /** Live events that arrived during a catch-up. */
    private var buffer: MutableList<BusEvent>? = null
    private var syncJob: Job? = null

    /** The periodic REST gap check — a silently dead socket's safety net. */
    private var gapJob: Job? = null

    /** Debounced `GET /agent/session` — resolves stale state. */
    private var resyncJob: Job? = null
    private var resyncAttempts = 0

    /** The turn bookkeeping the shown conversation's reset clears — the queues survive it. */
    fun resetTurns() {
        assignments.clear()
        liveTurns.clear()
    }

    /** A catch-up in flight: held live events die with the connection. */
    fun cancelCatchUp() {
        syncJob?.cancel()
        buffer = null
    }

    fun stop() {
        cancelCatchUp()
        resyncJob?.cancel()
        gapJob?.cancel()
        gapJob = null
    }

    /** A live event during a catch-up: buffered, replayed after. True when it was held. */
    fun bufferEvent(event: BusEvent): Boolean = buffer?.let { it += event; true } ?: false

    /** hello_ack: take the state, switch conversation if needed, catch up
     * over REST, then apply the live events buffered meanwhile. */
    fun onSnapshot(ack: BusEvent) {
        val json = ack.json
        val offset = json.optLong("server_time", System.currentTimeMillis()) - System.currentTimeMillis()
        host.snapshotMeta(offset, json.optBoolean("muted", false))
        val snapshotRef = json.optString("ref").ifEmpty { null }
        // Authoritative: a reconnect or restart can move the version
        // either way — always adopt what the ack says.
        val first = sync.apply(
            snapshotRef,
            json.optString("title").ifEmpty { null },
            json.optLong("conversation_version", -1),
            force = true,
        )
        host.publishConversation()
        // Authoritative like open_turns: what is still waiting per
        // conversation after a drop or a restart.
        queuedPrompts.applySnapshot(json.optJSONObject("queued"), offset)
        if (first) {
            host.conversationSwitched()
            EventLog.add("bus: conversation → ${sync.ref}" + (sync.title?.let { " ($it)" } ?: ""))
        } else {
            host.syncQueuedBubbles()
        }
        val open = HashSet<String>()
        json.optJSONArray("open_turns")?.let { arr ->
            for (i in 0 until arr.length()) {
                val t = arr.optJSONObject(i) ?: continue
                val turnId = t.optString("turn_id").ifEmpty { null } ?: continue
                open += turnId
                liveTurns += turnId
                assignments[turnId] = Assignment(
                    t.optString("target"), t.optString("source").ifEmpty { null }, t.optString("source_kind", "user"),
                )
            }
        }
        val pending = mutableListOf<BusEvent>()
        buffer = pending
        syncJob?.cancel()
        syncJob = scope.launch {
            val conv = sync.ref
            // Nothing loaded yet (a restored pin shows a conversation
            // before any snapshot): its latest page, not "everything after 0".
            val fresh = first || host.lastEventId() == 0L
            try {
                if (conv != null) {
                    val events = if (fresh) {
                        fetch(conv, null, PAGE_LIMIT)
                    } else {
                        fetch(conv, host.lastEventId(), CATCH_UP_LIMIT)
                    }
                    // History is shown, not spoken — except replies to our own
                    // pending take (onReply's catch-up rule). A focus change
                    // meanwhile loads its own page instead.
                    if (sync.ref == conv) for (ev in events) host.applyStored(ev, live = false, catchUp = true)
                }
            } catch (e: IOException) {
                EventLog.error("bus: catch-up failed (${e.message})")
            }
            if (buffer !== pending) return@launch // a newer snapshot or a drop took over
            host.catchUpDone(open)
            host.syncTurnRunning()
            buffer = null
            pending.forEach(host::onLive)
        }
    }

    /**
     * Every [GAP_CHECK_MS] while the service runs: fetch what came after
     * the catch-up cursor. A dead socket (half-open TCP the ping can't
     * see) never delivers live events, but the stored kinds still land —
     * this poll applies them in order and kicks the bus when the misses
     * are old enough to prove the socket, not just latency, dropped them.
     */
    fun startGapChecks() {
        if (gapJob != null) return
        gapJob = scope.launch {
            while (true) {
                delay(GAP_CHECK_MS)
                checkGap()
            }
        }
    }

    /** One gap check now — the chat surface opened. */
    fun checkGapNow() = scope.launch { checkGap() }

    private suspend fun checkGap() {
        if (buffer != null) return // a snapshot catch-up is converging already
        val conv = sync.ref ?: return
        val after = host.lastEventId()
        if (after == 0L) return // no cursor yet — the hello_ack page load owns the start
        try {
            val events = fetch(conv, after, CATCH_UP_LIMIT)
            if (events.isEmpty()) return
            EventLog.add("bus: gap check recovered ${events.size} stored events")
            var stale = false
            for (ev in events) {
                if (sync.ref == conv) host.applyStored(ev, live = false, catchUp = true)
                if (System.currentTimeMillis() - now(ev) > GAP_STALE_MS) stale = true
            }
            if (stale) host.gapDetected()
        } catch (e: IOException) {
            // Offline or the server is down — the bus loop owns recovery.
        }
    }

    /** `GET {base}/agent/conversations/{ref}/events` — the latest page, or what came after [after]. */
    private suspend fun fetch(conv: String, after: Long?, limit: Int): List<BusEvent> = withContext(Dispatchers.IO) {
        val url = Uri.parse(baseUrl() + "/agent/conversations/" + Uri.encode(conv) + "/events").buildUpon()
            .appendQueryParameter("limit", limit.toString())
            .appendQueryParameter("kinds", BusEvent.CHAT_KINDS.joinToString(","))
            .apply { if (after != null) appendQueryParameter("after", after.toString()) }
            .build().toString()
        val response = Http.get(url, readTimeoutMs = 10_000, auth = authHeader())
        if (response.code != 200) throw IOException("HTTP ${response.code}")
        val arr = JSONObject(response.body).optJSONArray("events") ?: return@withContext emptyList()
        (0 until arr.length()).mapNotNull { arr.optJSONObject(it)?.let(::BusEvent) }
    }

    /** The shown conversation's latest page (history: not spoken) — dropped if the phone moved on meanwhile. */
    fun loadLatestPage(conv: String) {
        scope.launch {
            try {
                val events = fetch(conv, null, PAGE_LIMIT)
                if (sync.ref == conv) events.forEach { host.applyStored(it, live = false, catchUp = false) }
            } catch (e: IOException) {
                EventLog.error("bus: history failed (${e.message})")
            }
        }
    }

    // ---- Session revalidation ----

    private data class SessionIdentity(val ref: String?, val title: String?, val version: Long)

    /** `GET {base}/agent/session` — the server-current conversation. */
    private suspend fun fetchSession(): SessionIdentity = withContext(Dispatchers.IO) {
        val response = Http.get(
            baseUrl() + "/agent/session",
            readTimeoutMs = 10_000,
            auth = authHeader(),
        )
        if (response.code != 200) throw IOException("HTTP ${response.code}")
        val json = JSONObject(response.body)
        SessionIdentity(
            json.optString("ref").ifEmpty { null },
            json.optString("title").ifEmpty { null },
            json.optLong("conversation_version", -1),
        )
    }

    /** Debounced session fetch: several stale hints (a burst of foreign
     * stored events, a stale snapshot) fold into one request. */
    fun requestResync(reason: String) {
        if (resyncJob?.isActive == true) return
        resyncJob = scope.launch {
            delay(RESYNC_DEBOUNCE_MS)
            revalidate(reason)
        }
    }

    /** Ask the server which conversation is current and converge on it:
     * the self-healing half of the bus contract for a missed
     * `conversation_changed` (docs/reference/event-bus.md). Decoupled, only the
     * server-current identity updates — a pinned phone is never pulled back. */
    suspend fun revalidate(reason: String) {
        if (baseUrl().isEmpty()) return
        try {
            val session = fetchSession()
            if (buffer != null) return // a snapshot catch-up is converging already
            val changed = sync.apply(session.ref, session.title, session.version)
            host.publishConversation()
            when {
                changed -> {
                    host.conversationSwitched()
                    resyncAttempts = 0
                    EventLog.add("bus: resync ($reason) → ${sync.ref}" + (sync.title?.let { " ($it)" } ?: ""))
                    val conv = sync.ref
                    if (conv != null) {
                        val events = fetch(conv, null, PAGE_LIMIT)
                        if (sync.ref == conv) events.forEach { host.applyStored(it, live = false, catchUp = false) }
                    }
                }
                sync.stale -> {
                    // A stale answer (older version, different ref): the
                    // GET raced a newer switch — retry, bounded.
                    scheduleResyncRetry(reason)
                    return
                }
                else -> resyncAttempts = 0
            }
        } catch (e: IOException) {
            EventLog.error("bus: session check failed (${e.message})")
            scheduleResyncRetry(reason)
        }
    }

    /** One more fetch after a short wait; past the cap the state stays
     * stale — the next event, reconnect or upload retries it. */
    private fun scheduleResyncRetry(reason: String) {
        if (++resyncAttempts > RESYNC_MAX_ATTEMPTS) {
            resyncAttempts = 0
            return
        }
        resyncJob = scope.launch {
            delay(RESYNC_RETRY_MS)
            revalidate(reason)
        }
    }

    // ---- Queue bookkeeping ----

    /** `turn_queued`: the prompt waits in [event]'s conversation behind its running turn. */
    fun onTurnQueued(event: BusEvent) {
        val turnId = event.turnId ?: return
        val prompt = QueuedPrompt(
            turnId = turnId,
            ref = event.ref,
            text = event.text,
            source = event.source,
            sourceKind = event.sourceKind,
            position = event.json.optInt("position", 0),
            at = now(event),
        )
        queuedPrompts.add(prompt)
        tracker.onEvent(event, SystemClock.elapsedRealtime())
        host.syncTurnRunning()
        if (prompt.ref == sync.ref) host.syncQueuedBubbles()
        EventLog.add(
            "blue: prompt $turnId queued" + (prompt.ref?.let { " in $it" } ?: "") +
                if (prompt.position > 0) " (#${prompt.position})" else ""
        )
    }

    /**
     * `turn_unqueued` / `turn_end {unqueued}`: the prompt left its queue and
     * never runs. `turn_end {merged}` leaves it too — folded into the batch
     * turn `merged_into` names, which the tracker then follows as ours.
     */
    fun onPromptUnqueued(event: BusEvent) {
        host.heldReplyGone(event.turnId) // it never runs — nothing held may flush
        if (dropQueuedPrompt(event.turnId)) {
            val into = event.string("merged_into")
            EventLog.add(
                "blue: prompt ${event.turnId} " +
                    if (into != null) "merged into $into" else "unqueued",
            )
        }
        tracker.onEvent(event, SystemClock.elapsedRealtime())
        host.syncTurnRunning()
    }

    /**
     * The prompt's turn started (or it was dropped): out of the queue map —
     * and off the chat when its conversation is the one on screen. True when
     * an entry was waiting.
     */
    fun dropQueuedPrompt(turnId: String?): Boolean {
        val removed = queuedPrompts.remove(turnId) ?: return false
        if (removed.ref == sync.ref) host.syncQueuedBubbles()
        return true
    }

    private companion object {
        /** The chat keeps 50 messages; one page is enough. */
        const val PAGE_LIMIT = 50
        const val CATCH_UP_LIMIT = 1000

        /** Stale hints inside this window fold into one session fetch. */
        const val RESYNC_DEBOUNCE_MS = 400L
        const val RESYNC_RETRY_MS = 3_000L
        const val RESYNC_MAX_ATTEMPTS = 3

        /** REST gap-check cadence — a few hundred bytes per tick when idle. */
        const val GAP_CHECK_MS = 180_000L

        /** A missed event this old can't be socket latency — the socket is dead. */
        const val GAP_STALE_MS = 30_000L
    }
}
