package com.bluesmart.recorder.blue

import android.content.Context
import android.net.Uri
import android.os.SystemClock
import android.widget.Toast
import com.bluesmart.recorder.R
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.service.ServiceStatus
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collectLatest
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject
import java.io.IOException

/**
 * Blue mode's reply side, owned by the service while blue mode is on: the
 * bus connection, the turns this phone started, the chat list and the
 * speech queue. Follows the bus contract (docs/reference/event-bus.md): the socket
 * brings live events only; on every `hello_ack` the phone catches up over
 * REST and merges by event id. It speaks a reply when the server assigned
 * the turn to this phone and its own settings allow the turn's source.
 * [scope] must run on the main thread.
 */
class BlueReplies(private val context: Context, private val scope: CoroutineScope) : SecretaryBus.Listener {

    private val prefs = BluePrefs(context)
    private val clientId = prefs.clientId
    private val tracker = TurnTracker(clientId)
    private val speaker = ReplySpeaker(context, scope)
    private val earcons = Earcons(isMuted = { appMuted })
    // The hello announces the pinned focus (null = coupled) on every (re)connect.
    private val bus = SecretaryBus(context, scope, { prefs.baseUrl }, clientId, this) { sync.pinned }
    private var speakingWatch: Job? = null

    /** Server UTC clock minus the phone's, from hello_ack. */
    private var clockOffset = 0L
    private var muted = false
    /** Last bus state — the chat-opened hook kicks the reconnect backoff when down. */
    private var busUp = false
    /** Highest stored event id applied: the catch-up cursor. */
    private var lastId = 0L
    private val seen = HashSet<Long>()
    /** Who started each of our takes, to label the transcript in the chat. */
    private val origins = HashMap<String, String>()
    /** Speak-last candidates: the latest eligible reply of each open turn, spoken at its end. */
    private val heldReplies = HeldReplies()

    /** Snapshot/catch-up, resync and queue bookkeeping — this file's chat/speech side answers [Host]. */
    private val replyHost = object : ReplySync.Host {
        override fun publishConversation() = this@BlueReplies.publishConversation()
        override fun conversationSwitched() = resetConversation()
        override fun applyStored(event: BusEvent, live: Boolean, catchUp: Boolean) =
            apply(event, live, catchUp)
        override fun syncQueuedBubbles() = this@BlueReplies.syncQueuedBubbles()
        override fun syncTurnRunning() = this@BlueReplies.syncTurnRunning()
        override fun onLive(event: BusEvent) = this@BlueReplies.onLive(event)
        override fun snapshotMeta(clockOffset: Long, muted: Boolean) {
            this@BlueReplies.clockOffset = clockOffset
            this@BlueReplies.muted = muted
        }
        override fun lastEventId(): Long = lastId
        override fun catchUpDone(open: Set<String>) {
            val lost = tracker.closeNotIn(open, queuedPrompts.turnIds())
            if (lost.isNotEmpty()) noReply(lost.map { it.turnId })
        }
        override fun heldReplyGone(turnId: String?) = heldReplies.drop(turnId)
        override fun gapDetected() {
            EventLog.add("bus: gap check found stale misses — reconnecting")
            bus.restart()
        }
    }
    private val replySync =
        ReplySync(scope, tracker, replyHost, { prefs.baseUrl }, { prefs.authHeader() }, ::now)
    private val sync: ConversationSync get() = replySync.sync
    private val queuedPrompts: PromptQueue get() = replySync.queuedPrompts
    private val liveTurns: HashSet<String> get() = replySync.liveTurns
    private val assignments: HashMap<String, ReplySync.Assignment> get() = replySync.assignments

    /**
     * Set by the service: an auto-enqueued reply meant for this phone
     * actually began playing — the TTS layer's "this gets said" verdict
     * after every suppression path (quiet directive, mutes, disallowed
     * source, stale catch-up). The "rearm when agent replies" trigger;
     * the service decides what to do with it.
     */
    var onAutoReplySpoken: (() -> Unit)? = null

    /**
     * Set by the service: the turn's LAST auto read ran to completion —
     * the only reply event that owes the hands-free mic a reopen.
     * Manual bubble reads and reads cut short never reach here; the
     * service decides what to do with it.
     */
    var onTurnEndReplyRead: (() -> Unit)? = null

    /**
     * Set by the service: a `music_mode` bus event arrived — action is
     * `enter` or `interrupt`, `text` the optional interruption message.
     * The service owns the transition (call link, session, focus).
     */
    var onMusicMode: ((action: String?, text: String?) -> Unit)? = null

    /**
     * Set by the service: the followed conversation changed — a live
     * `conversation_changed`, a snapshot naming another ref, a resync, or
     * a server change; every path funnels through [resetConversation].
     * The hands-free brake: the service decides what to do with it.
     */
    var onConversationSwitch: (() -> Unit)? = null

    /**
     * Music mode mirrors the service's: it mutes the speech queue (the
     * interrupt is the exception) and the earcons — both would grab the
     * audio route back from the music.
     */
    private var musicMode = false

    fun setMusicMode(on: Boolean) {
        musicMode = on
        speaker.musicMode = on
    }

    /**
     * The app's global mute (pref `blue_muted`): nothing is spoken and no
     * earcon plays — takes keep recording and sending and replies still
     * land in the chat. Not to be confused with [muted], the bus's
     * `speak_mute` flag from the server.
     */
    private var appMuted = false

    fun setAppMuted(on: Boolean) {
        appMuted = on
        speaker.muted = on
    }

    /** Speech queue state read at the source — the ServiceStatus mirror lags a coroutine hop. */
    fun speechPendingNow(): Boolean = speaker.pending.value

    /** The music-mode interruption: cut anything pending and say this now. */
    fun interrupt(text: String) = speaker.interrupt(text)

    fun start() {
        speaker.onReplyStarted = { id -> BlueChat.mark(id, ChatMark.SPOKEN) }
        speaker.onAutoReplySpoken = { onAutoReplySpoken?.invoke() }
        speaker.onTurnEndReplyRead = { onTurnEndReplyRead?.invoke() }
        setAppMuted(prefs.muted)
        BlueChat.reset(prefs.env)
        BlueChat.onViewed = { chatOpened() }
        restoreFocus()
        bus.start()
        replySync.startGapChecks()
        // The current conversation is server truth — learn it even if
        // the socket takes a while (or never) to connect.
        scope.launch { replySync.revalidate("start") }
        speakingWatch = scope.launch {
            launch {
                speaker.speaking.collectLatest { speaking -> ServiceStatus.update { it.copy(speaking = speaking) } }
            }
            launch {
                speaker.speakingMessageId.collectLatest { id ->
                    ServiceStatus.update { it.copy(speakingMessageId = id) }
                }
            }
            launch {
                speaker.pending.collectLatest { pending ->
                    ServiceStatus.update { it.copy(speechPending = pending) }
                }
            }
        }
    }

    fun stop() {
        BlueChat.onViewed = null
        speakingWatch?.cancel()
        replySync.stop()
        bus.stop()
        speaker.shutdown()
        earcons.release()
        ServiceStatus.update {
            it.copy(speaking = false, speakingMessageId = null, turnStatus = null, turnRunning = false, speechPending = false)
        }
    }

    /** Env or server URL changed: new connection, empty chat, no turns. */
    fun serverChanged() {
        tracker.clear()
        origins.clear()
        queuedPrompts.clear()
        sync.reset()
        restoreFocus() // the new env's own pin, if any
        resetConversation()
        setTurnStatus(null)
        syncTurnRunning()
        bus.restart()
        replySync.requestResync("server changed")
    }

    // ---- From the service ----

    /**
     * Outcome of an upload: speaks it, and starts following the turn when
     * it was sent. [conversation] is the ref the take was pinned to at
     * dictate time — a server answer naming another ref means it went
     * somewhere unexpected, not that the followed conversation changed.
     */
    fun onUpload(upload: UploadResult, origin: String?, limitReached: Boolean, conversation: String? = null) {
        val turnId = upload.turnId
        if (upload.ok && turnId != null) {
            // A bus prompt already registered at send time — re-registering
            // would reset a QUEUED it may have earned meanwhile back to SENT.
            if (!tracker.owns(turnId)) {
                val pin = upload.ref ?: conversation ?: sync.ref
                // A turn running (or prompts waiting) in the pinned
                // conversation means the server queues this prompt —
                // register it QUEUED already so it can't steal `latest`
                // before `turn_queued` lands.
                val queued = ReplyPolicy.queuedBehind(tracker, queuedPrompts, pin)
                tracker.register(
                    turnId, SystemClock.elapsedRealtime(), pin,
                    if (queued) TurnState.QUEUED else TurnState.SENT,
                )
            } else if (upload.ref != null && upload.ref != tracker.get(turnId)?.ref) {
                tracker.repin(turnId, upload.ref)
            }
            sync.trackBackground(turnId, upload.ref ?: conversation)
            syncTurnRunning()
            origin?.let { origins[turnId] = it }
            setTurnStatus(context.getString(R.string.blue_watch_sent))
            // An unpinned take joined whatever conversation the server has
            // now: a different ref than the tracked one means we missed the
            // switch — catch up then, or when no snapshot came yet.
            if (upload.ref != null && upload.ref != conversation) sync.owns(upload.ref)
            if (sync.stale || sync.ref == null) replySync.requestResync("upload")
        }
        val phrase = context.getString(upload.outcome.label)
        when {
            // A silent take was dropped before upload — shown, not spoken:
            // a quiet room must not earn an "Error" every loop iteration.
            upload.outcome == UploadOutcome.SILENT -> setTurnStatus(phrase)
            !upload.ok -> speaker.status(context.getString(R.string.blue_error_prefix, phrase))
            limitReached -> speaker.status(context.getString(R.string.blue_limit_sent))
            prefs.speakSent -> speaker.status(phrase)
        }
    }

    /** The conversation the phone is following; prompts pin themselves to it. */
    val conversationRef: String? get() = sync.ref

    /**
     * The chat surface opened (BlueChat.onViewed): a socket in backoff
     * gets an immediate retry instead of waiting out its delay, and one
     * REST gap check fills whatever a silently dead socket missed —
     * messages then appear without the user having to send a prompt.
     */
    fun chatOpened() {
        if (!busUp) bus.restart()
        replySync.checkGapNow()
    }

    // ---- Focus (coupled / decoupled, docs/reference/event-bus.md) ----

    /** The env's persisted pin back into the sync state — before the hello carries it. */
    private fun restoreFocus() {
        val pin = prefs.focusRef(prefs.env) ?: return
        sync.pin(pin)
        publishConversation()
        EventLog.add("bus: focus restored → $pin")
        fetchIdentity(pin)
    }

    /**
     * The user's focus pick (the picker, through the service): [ref] pins
     * the phone to that conversation — decoupled, server switches no longer
     * move it; null couples it again (follow the server-current one). Never
     * calls the global resume: only this phone moves.
     */
    fun setFocus(ref: String?) {
        val target = ref?.ifBlank { null }
        if (target == sync.pinned) return
        applyFocus(target, if (target == null) "coupled" else "picked")
    }

    /**
     * Pin / unpin, persist, announce (`{type:"focus"}` — the socket is
     * ordered, so it lands before any prompt sent after it; offline, the
     * next hello carries it), and move the chat when the shown
     * conversation changed: the same reset/catch-up path as a server switch.
     */
    private fun applyFocus(target: String?, reason: String) {
        prefs.setFocusRef(prefs.env, target)
        // Coupling keeps the stage until the server answers: this phone may
        // lead (the global conversation moves to it) or follow (the revalidate
        // below moves the stage) — docs/reference/event-bus.md §11.
        var current: String? = null
        val changed = if (target == null) {
            if (reason == "coupled") {
                current = sync.couple()
                false
            } else {
                sync.unpin()
            }
        } else {
            sync.pin(target)
        }
        if (!bus.send(SecretaryBus.focusMessage(target, current))) {
            EventLog.add("bus: focus held for the next hello")
        }
        publishConversation()
        EventLog.add(
            "bus: focus → " + (target ?: "server current ${sync.serverRef ?: "(unknown)"}") + " ($reason)"
        )
        if (changed) {
            resetConversation()
            sync.ref?.let(replySync::loadLatestPage)
        }
        if (target == null) {
            // Coupled again: the server-current ref is the truth.
            scope.launch { replySync.revalidate("coupled") }
        } else {
            fetchIdentity(target)
        }
    }

    /**
     * The pinned conversation is gone ([why]: deleted, or the server
     * refused the focus): stay decoupled but re-pin to the server-current
     * one ([current] when the event names it), reload, and say so. Only
     * with no server-current ref known does the phone couple again.
     */
    private fun onFocusLost(ref: String?, current: String?, why: Int) {
        if (ref == null || ref != sync.pinned) return
        val fallback = (current ?: sync.serverRef)?.takeIf { it != ref }
        EventLog.error("bus: focused conversation $ref gone — falling back to ${fallback ?: "server current"}")
        applyFocus(fallback, "fallback")
        val phrase = context.getString(why, sync.title ?: sync.ref ?: "?")
        setTurnStatus(phrase)
        Toast.makeText(context, phrase, Toast.LENGTH_SHORT).show()
    }

    /** `GET /conversations/{ref}/identity`: the pinned conversation's title, without switching to it. */
    private fun fetchIdentity(ref: String) {
        if (prefs.baseUrl.isEmpty()) return
        scope.launch {
            try {
                val json = SecretaryApi(context).conversationIdentity(ref)
                val title = if (json.isNull("title")) null else json.optString("title").ifEmpty { null }
                if (sync.retitle(ref, title)) publishConversation()
            } catch (e: Exception) {
                EventLog.error("bus: identity of $ref failed (${e.message})")
            }
        }
    }

    /** Mirror the shown / server-current / pinned identity into the chat state. */
    private fun publishConversation() =
        BlueChat.setConversation(sync.ref, sync.title, sync.serverRef, sync.decoupled)

    /**
     * Submits an already-transcribed take as a prompt over the bus (hands-free
     * path): same effect as the voice server's forward — the turn's source is
     * this phone's client_id, so the reply is assigned to it. Pinned to
     * [conversation] — the ref the take was dictated in, else the followed
     * one — so the server's per-conversation queue holds it behind a running
     * turn there instead of landing in whatever conversation is current then.
     * The turn is followed at once: the server may queue it (`turn_queued`)
     * or run it now. False when the bus is offline.
     */
    fun submitPrompt(text: String, turnId: String, conversation: String? = null): Boolean {
        val ref = conversation ?: sync.ref
        val message = JSONObject()
            .put("type", "prompt")
            .put("text", text)
            .put("turn_id", turnId)
        ref?.let { message.put("conversation", it) }
        val sent = bus.send(message)
        if (sent) {
            // A turn running (or prompts waiting) in the pinned
            // conversation means the server queues this prompt —
            // register it QUEUED already so the send → `turn_queued`
            // window can't crown it `latest`.
            val queued = ReplyPolicy.queuedBehind(tracker, queuedPrompts, ref)
            tracker.register(
                turnId, SystemClock.elapsedRealtime(), ref,
                if (queued) TurnState.QUEUED else TurnState.SENT,
            )
            sync.trackBackground(turnId, ref)
            syncTurnRunning()
            EventLog.add("blue: prompt $turnId submitted over the bus" + (ref?.let { " → $it" } ?: ""))
        } else {
            EventLog.error("blue: prompt $turnId not sent (bus offline)")
        }
        return sent
    }

    /**
     * Drops [turnId]'s prompt from its conversation's queue
     * (`DELETE /conversations/{ref}/queued/{turn_id}`): it never runs. The
     * `turn_unqueued` + `turn_end {unqueued}` it answers remove the bubble
     * on every client. REST, not the bus `unqueue`, so it also works while
     * the socket is down.
     */
    fun unqueue(turnId: String) {
        scope.launch {
            val ref = queuedPrompts.find(turnId)?.ref ?: sync.ref
            if (ref == null || prefs.baseUrl.isEmpty()) {
                EventLog.error("blue: unqueue $turnId — no conversation")
                return@launch
            }
            try {
                val url = prefs.baseUrl + "/agent/conversations/" + Uri.encode(ref) +
                    "/queued/" + Uri.encode(turnId)
                val code = withContext(Dispatchers.IO) {
                    Http.delete(url, readTimeoutMs = 10_000, auth = prefs.authHeader()).code
                }
                if (code in 200..299 || code == 404) {
                    // Gone either way (404: it already left the queue or started).
                    EventLog.add("blue: prompt $turnId unqueued" + if (code == 404) " (already gone)" else "")
                } else {
                    EventLog.error("blue: unqueue $turnId failed (HTTP $code)")
                }
            } catch (e: IOException) {
                EventLog.error("blue: unqueue $turnId failed (${e.message})")
            }
        }
    }

    /** A status line both spoken and shown as the turn status (e.g. "Hands-free stopped"). */
    fun announce(phrase: String) {
        speaker.status(phrase)
        setTurnStatus(phrase)
    }

    /** A take starts: cut the speech; queued replies wait for the take to end. */
    fun onTakeStarted() {
        speaker.pauseForTake()
        setTurnStatus(null)
    }

    fun limitWarning() = earcons.limitWarning()

    /** Watch "previous": read the last reply again. */
    fun repeat() {
        if (!speaker.repeat()) speaker.status(context.getString(R.string.blue_nothing_to_repeat))
    }

    /** Stop the reply speech in flight — the turn itself keeps running. */
    fun stopSpeaking() = speaker.stopAll()

    /** Watch "next": stop speaking; interrupt every conversation one of our turns still runs in. */
    fun stopAndInterrupt() {
        heldReplies.clear() // the rest of the turn is no longer wanted — nothing resumes
        speaker.stopAll()
        tracker.running().map { it.ref }.distinct().forEach { ref ->
            val message = JSONObject().put("type", "interrupt")
            ref?.let { message.put("conversation", it) }
            val sent = bus.send(message)
            if (sent) EventLog.add("blue: interrupt sent" + (ref?.let { " → $it" } ?: ""))
            else EventLog.error("blue: interrupt not sent (bus offline)")
        }
    }

    /**
     * Chat screen: a tap on the message being read stops the speech
     * (queue included) — a "shush", answered true so the caller can
     * brake the hands-free loop; a tap on any other complete message
     * reads it — a MANUAL read: it never arms the hands-free mic.
     */
    fun speakMessage(id: Long): Boolean {
        if (speaker.speakingMessageId.value == id) {
            speaker.stopAll()
            return true
        }
        val message = BlueChat.message(id) ?: return false
        if (!message.final) return false // still streaming — nothing complete to read yet
        speaker.stopAll()
        speaker.reply(SpeechText.clean(message.text), id, message.lang, ReplyOrigin.MANUAL)
        return false
    }

    // ---- SecretaryBus.Listener ----

    override fun onBusState(state: BusState, error: String?) {
        busUp = state == BusState.CONNECTED
        if (state != BusState.CONNECTED) replySync.cancelCatchUp()
        ServiceStatus.update { it.copy(bus = state, busError = error) }
    }

    override fun onBusEvent(event: BusEvent) {
        if (event.type == "hello_ack") {
            replySync.onSnapshot(event)
            return
        }
        if (replySync.bufferEvent(event)) return
        onLive(event)
    }

    // ---- Snapshot and catch-up ----

    private fun resetConversation() {
        lastId = 0
        seen.clear()
        replySync.resetTurns()
        heldReplies.clear()
        BlueChat.reset(prefs.env)
        publishConversation()
        syncQueuedBubbles()
        syncTurnRunning()
        speaker.forgetMessage() // the bubble being read is gone
        onConversationSwitch?.invoke()
    }

    /** The followed conversation's queue, re-rendered as chat bubbles. */
    private fun syncQueuedBubbles() =
        BlueChat.setQueued(queuedPrompts.forRef(sync.ref)) { tracker.owns(it) }

    // ---- Applying events ----

    private fun onLive(event: BusEvent) {
        // Queue bookkeeping precedes the foreign-ref checks: a queue
        // event names the ref it waits in but is never a missed switch —
        // a queued prompt's closing `turn_end {unqueued|merged}` is
        // stored in its own conversation while the turn it waited
        // behind runs.
        when {
            event.type == "turn_queued" -> {
                replySync.onTurnQueued(event)
                return
            }
            event.type == "turn_unqueued" ||
                (event.type == "turn_end" &&
                    (event.json.optBoolean("unqueued") || event.json.optBoolean("merged"))) -> {
                replySync.onPromptUnqueued(event)
                return
            }
        }
        // A turn running in another conversation (switched away
        // mid-turn, or a prompt sent there): never rendered or spoken
        // here — and not a missed switch.
        if ((event.stored || event.type == "speech_assign") &&
            sync.background(event.type, event.turnId, event.ref, event.json.optLong("conversation_version", -1))
        ) {
            noteTurnEvent(event)
            return
        }
        // A stored event (or an assign stamped with the active ref) for
        // another conversation means the live switch was missed — go
        // stale and revalidate over REST instead of silently dropping.
        // Decoupled, it is just another conversation's traffic.
        if ((event.stored || event.type == "speech_assign") && !sync.owns(event.ref)) {
            noteTurnEvent(event)
            if (!sync.decoupled) replySync.requestResync("event for ${event.ref}")
            return
        }
        when (event.type) {
            "speak_mute" -> muted = event.json.optBoolean("muted", false)
            "conversation_changed" -> {
                val newRef = event.string("ref")
                val follow = sync.follows(event.nullableString("from_ref"), newRef)
                val changed = sync.apply(
                    newRef,
                    event.string("title"),
                    event.json.optLong("conversation_version", -1),
                )
                publishConversation()
                when {
                    // A tool in our pinned conversation switched: follow it.
                    follow && newRef != null -> applyFocus(newRef, "followed")
                    changed -> {
                        resetConversation()
                        EventLog.add("bus: conversation → $newRef" + (sync.title?.let { " ($it)" } ?: ""))
                        // Show its latest page (history: not spoken).
                        if (newRef != null) replySync.loadLatestPage(newRef)
                    }
                    // Decoupled: the server moved, the phone stays on its pin.
                    sync.decoupled -> EventLog.add("bus: server current → $newRef (pinned on ${sync.pinned})")
                    // A stale snapshot naming a different ref — the REST
                    // answer decides which side is right.
                    sync.stale -> replySync.requestResync("stale conversation_changed")
                }
            }
            // Not stored: no dedupe/catch-up bookkeeping, just the title.
            "conversation_titled" -> if (sync.retitle(event.string("ref"), event.string("title"))) {
                publishConversation()
                EventLog.add("bus: titled ${sync.ref} (${sync.title})")
            }
            // Not stored, broadcast: a binding/title change of some conversation —
            // only the shown one's title matters here.
            "conversation_identity" -> if (sync.retitle(event.string("ref"), event.nullableString("title"))) {
                publishConversation()
            }
            "conversation_created" -> {
                val newRef = event.string("ref")
                EventLog.add(
                    "bus: conversation $newRef created" +
                        if (event.json.optBoolean("activate", true)) "" else " (not activated)"
                )
                // Made by a tool in our pinned conversation: follow it.
                if (sync.follows(event.nullableString("from_ref"), newRef)) applyFocus(newRef, "followed")
            }
            // A conversation_changed for a deleted CURRENT one came first;
            // this one matters when it was our pin.
            "conversation_deleted" -> onFocusLost(
                event.string("ref"), event.nullableString("current"), R.string.blue_focus_deleted,
            )
            // This phone's own tool request ran isolated (a decoupled
            // new/resume — the global conversation did not move): re-pin
            // to the named ref — the same move as a from_ref follow.
            "focus_directive" -> if (event.string("client_id") == clientId) {
                sync.directiveTarget(event.string("ref"))?.let { applyFocus(it, "directive") }
            }
            // Broadcast: only ours, and only for the ref we still pin.
            "focus_refused" -> if (event.string("client_id") == clientId) {
                onFocusLost(event.nullableString("conversation"), null, R.string.blue_focus_refused)
            }
            "speech_assign" -> event.turnId?.let { turnId ->
                liveTurns += turnId
                assignments[turnId] = ReplySync.Assignment(event.string("target") ?: "none", event.source, event.sourceKind)
                replySync.dropQueuedPrompt(turnId) // its turn started — waiting is over
                tracker.onEvent(event, SystemClock.elapsedRealtime())
                syncTurnRunning()
            }
            "agent_chunk" -> {
                val turnId = event.turnId ?: return
                // Orphan chunks (we joined mid-message) wait for the full agent_message.
                if (turnId !in liveTurns) return
                BlueChat.appendChunk(turnId, event.text, now(event), tracker.owns(turnId))
            }
            "message_end" -> {
                val turnId = event.turnId ?: return
                // Same gate as chunks: a boundary of a turn we didn't
                // see start (or a background turn) is not ours to close.
                if (turnId !in liveTurns) return
                BlueChat.clearProgress()
                val own = tracker.owns(turnId)
                val ownLatest = own && tracker.latest?.turnId == turnId
                tracker.onEvent(event, SystemClock.elapsedRealtime())
                syncTurnRunning()
                // The message is complete NOW — the stored agent_message
                // echo only reconciles it later (confirmReply). A null
                // means the echo already rendered and judged it.
                val messageId = BlueChat.closeBoundary(turnId, event.text, event.msgIndex, now(event), own, event.lang)
                if (messageId != null) onReply(turnId, event, messageId, ownLatest, live = true)
            }
            // Live control event from the secretary's music_mode tool —
            // not stored, not conversation-bound: the service owns it.
            "music_mode" -> onMusicMode?.invoke(event.string("action"), event.string("text"))
            // Broadcast, not stored: a dispatched coding session ended —
            // a clean finish's merge offer arrives separately, as the
            // stored merge_offer record this conversation's history
            // replays through apply().
            "agent_finished" -> onAgentFinished(event)
            else -> if (event.stored) {
                if (event.type == "user_message" || event.type == "event_message") event.turnId?.let { liveTurns += it }
                apply(event, live = true, catchUp = false)
            }
        }
    }

    /**
     * `agent_finished` — log every finish. A successful one's merge
     * offer is the stored `merge_offer` record apply() renders as the
     * inline bubble; nothing to surface here.
     */
    private fun onAgentFinished(event: BusEvent) {
        val blueId = event.string("blue_id")
        val kind = event.string("exit_kind") ?: event.string("state") ?: "done"
        EventLog.add("bus: agent ${blueId ?: "?"} $kind")
    }

    /** Render a stored event once and act on it for our turns. */
    private fun apply(event: BusEvent, live: Boolean, catchUp: Boolean) {
        val id = event.id ?: return
        if (!seen.add(id)) return
        if (id > lastId) lastId = id
        val at = now(event)
        val turnId = event.turnId
        val own = tracker.owns(turnId)
        val ownLatest = own && tracker.latest?.turnId == turnId
        val update = tracker.onEvent(event, SystemClock.elapsedRealtime())
        syncTurnRunning()
        when (event.type) {
            "user_message" -> {
                replySync.dropQueuedPrompt(turnId) // its turn started — waiting is over
                BlueChat.addUser(event.text, at, turnId, event.source, own, origins[turnId])
                if (ownLatest) setTurnStatus(context.getString(R.string.blue_watch_thinking))
            }
            "event_message" -> {
                replySync.dropQueuedPrompt(turnId)
                BlueChat.addNotice(event.text, at, turnId, own = false)
            }
            "agent_message" -> {
                BlueChat.clearProgress() // a reply bubble replaces the work line
                val quiet = event.quietText
                if (quiet != null) {
                    // Text-only (`__QUIET__` / `__WAIT_ON__`): render, never
                    // speak; a bare sentinel renders nothing.
                    if (quiet.isNotEmpty()) BlueChat.addQuiet(quiet, at, turnId, own, event.msgIndex)
                    return
                }
                // The stored echo of a boundary-closed bubble fills in
                // the authoritative text — it was already rendered and
                // spoken (or deliberately not) at the live `message_end`.
                val confirmed = turnId?.let { BlueChat.confirmReply(it, event.msgIndex, event.text) }
                val messageId = confirmed ?: BlueChat.finishReply(turnId, event.text, at, own, event.msgIndex, event.lang)
                if (turnId != null && (live || catchUp) && confirmed == null) {
                    onReply(turnId, event, messageId, ownLatest, live)
                }
            }
            "turn_end" -> {
                BlueChat.clearProgress() // the session went idle
                if (turnId != null) {
                    liveTurns -= turnId
                    replySync.dropQueuedPrompt(turnId) // a queued prompt's end came with the catch-up
                    // Speak-last: the turn's last eligible reply, held
                    // until now — a turn ending with none speaks nothing,
                    // and a cut turn drops its held reply instead of
                    // reading the tail.
                    if (event.json.optBoolean("interrupted", false)) {
                        heldReplies.drop(turnId)
                        speaker.dropTurn(turnId)
                    } else {
                        // Speak-last releases the held last reply now;
                        // speak-last-off replies went out as they
                        // landed — either way markTurnFinal flags the
                        // turn's last auto read: only finishing it owes
                        // the mic a reopen.
                        heldReplies.flush(turnId)?.let { speakReply(it.text, it.messageId, it.lang, turnId) }
                        speaker.markTurnFinal(turnId)
                    }
                    // Safety net: a bubble still streaming can no longer
                    // complete — never left as "typing…".
                    BlueChat.endReply(
                        turnId,
                        interrupted = event.json.optBoolean("interrupted", false),
                        error = event.string("error"),
                    )
                }
                if (update is TurnUpdate.Failed) {
                    BlueChat.markTurn(update.turnId, if (update.interrupted) ChatMark.INTERRUPTED else ChatMark.ERROR)
                    if (!update.interrupted && ownLatest) {
                        speaker.status(context.getString(R.string.blue_agent_error))
                        setTurnStatus(context.getString(R.string.blue_agent_error))
                    }
                }
            }
            "journal" -> {
                // Live only: journal frames are the agent's work feed
                // (catch-up never asks for the kind). A `message` frame
                // is a reply landing — its agent_message clears the line.
                if (live) {
                    val frame = event.json.optJSONObject("frame")
                    if (frame?.optString("kind") == "message") {
                        BlueChat.clearProgress()
                    } else {
                        frame?.let { BlueChat.frameLetter(it) }
                            ?.let { BlueChat.progressTick(it, at) }
                    }
                }
            }
            "merge_offer" -> {
                // The stored record IS the inline merge-to-main bubble;
                // its live status resolves via the merge-status endpoint
                // once the bubble shows.
                mergeOfferFor(event)?.let { BlueChat.addMergeOffer(it, at) }
            }
            "notice" -> {
                BlueChat.addNotice(event.text, at, turnId, own)
                if (update is TurnUpdate.Dropped && ownLatest && (live || catchUp)) {
                    val phrase = context.getString(R.string.blue_not_understood)
                    speaker.status(phrase)
                    setTurnStatus(phrase)
                }
            }
        }
    }

    /**
     * Whether to speak a reply (docs/reference/event-bus.md, "Who speaks"): the server
     * assigned the turn to this phone, and our settings allow its source.
     * Of our own turns only the latest speaks; from a catch-up, only a reply
     * to our own turn, younger than the catch-up limit. With speak-last on
     * (the default) an eligible reply is held, not spoken — the turn's last
     * one is released at `turn_end` (the web client's `st.last`).
     */
    private fun onReply(turnId: String, event: BusEvent, messageId: Long, ownLatest: Boolean, live: Boolean) {
        if (ownLatest) setTurnStatus(SpeechText.excerpt(event.text))
        val a = assignments[turnId]
        val automated = (a?.sourceKind ?: event.sourceKind) == "automation"
        val ours = ReplyPolicy.replyOurs(live, a, ownLatest, tracker.owns(turnId), clientId)
        val ageMs = event.idMillis?.let { System.currentTimeMillis() + clockOffset - it } ?: 0
        val allowed = ReplyPolicy.replyAllowed(
            ours, muted, appMuted, automated, prefs.speakAutomated, prefs.speakReplies,
        )
        when {
            !allowed -> Unit // shown only
            ReplyPolicy.catchUpStale(live, ageMs, prefs.catchUpMinutes) ->
                BlueChat.mark(messageId, ChatMark.UNHEARD)
            prefs.speakLastOnly -> heldReplies.hold(turnId, SpeechText.clean(event.text), messageId, event.lang)
            else -> speakReply(SpeechText.clean(event.text), messageId, event.lang, turnId)
        }
    }

    /** Earcon + enqueue — every reply that will actually be read goes through here. */
    private fun speakReply(text: String, messageId: Long, lang: String?, turnId: String) {
        if (!musicMode && !ServiceStatus.current.recording) earcons.replyArrived()
        speaker.reply(text, messageId, lang, ReplyOrigin.AUTO, turnId)
    }

    private fun noReply(turnIds: List<String>) {
        val phrase = context.getString(R.string.blue_no_reply)
        turnIds.forEach { turnId ->
            EventLog.error("blue: no reply for turn $turnId")
            BlueChat.addNotice(phrase, System.currentTimeMillis(), turnId)
        }
        if (!musicMode && !ServiceStatus.current.recording) earcons.noReply()
        speaker.status(phrase)
        setTurnStatus(phrase)
    }

    /** Phone time of an event, from its id and the clock offset. */
    private fun now(event: BusEvent): Long =
        event.idMillis?.let { it - clockOffset } ?: System.currentTimeMillis()

    /** What the watch shows as the media title while idle in blue mode. */
    private fun setTurnStatus(text: String?) = ServiceStatus.update { it.copy(turnStatus = text) }

    /**
     * Turn bookkeeping for events the chat skips (a background turn, a
     * missed switch): an own turn's end still counts — dropped before
     * this, its `turn_end` would latch `turnRunning` and wedge the
     * hands-free loop.
     */
    private fun noteTurnEvent(event: BusEvent) {
        replySync.dropQueuedPrompt(event.turnId) // a queued prompt of ours may run there
        // Its end arrives here, not at apply's turn_end — nothing held may flush.
        if (event.type == "turn_end") {
            heldReplies.drop(event.turnId)
            speaker.dropTurn(event.turnId)
        }
        tracker.onEvent(event, SystemClock.elapsedRealtime())
        syncTurnRunning()
    }

    /**
     * Mirrors "a turn of ours runs in the followed conversation" into the
     * shared state — the hands-free loop gate reads it. A prompt queued
     * there does not count: the mic may reopen while it waits.
     */
    private fun syncTurnRunning() =
        ServiceStatus.update { it.copy(turnRunning = tracker.runningIn(sync.ref).isNotEmpty()) }

}
