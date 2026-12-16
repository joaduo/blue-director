package com.bluesmart.recorder.blue

import android.content.Context
import com.bluesmart.recorder.audio.CallLink
import com.bluesmart.recorder.log.EventLog
import com.bluesmart.recorder.service.ServiceStatus
import com.bluesmart.recorder.tts.InitStatus
import com.bluesmart.recorder.tts.OutputUsage
import com.bluesmart.recorder.tts.TtsController
import com.bluesmart.recorder.tts.TtsPrefs
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import java.text.BreakIterator

/**
 * Who enqueued a spoken item — the hands-free arming rule keys off it.
 */
enum class ReplyOrigin {
    /**
     * Enqueued by the agent-turn pipeline ([BlueReplies]' reply events,
     * the music-mode interruption). Only an AUTO read may arm the
     * hands-free loop — and only the turn's LAST one, flagged by
     * [ReplySpeaker.markTurnFinal] at `turn_end`.
     */
    AUTO,

    /** Enqueued by the user (a chat-bubble tap, "repeat") — never arms the mic. */
    MANUAL,
}

/** The `turn_end` verdict for a turn's last auto read — see [resolveTurnFinal]. */
internal enum class TurnFinalMark {
    /** Still queued or in flight — flagged; finishing its read owes the mic a reopen. */
    PENDING,

    /** Already read to the end — the reopen is owed now. */
    READ,

    /** Cut, dropped or never enqueued — nothing is owed. */
    NONE,
}

internal data class ReplyItem(
    val text: String,
    val status: Boolean,
    val messageId: Long?,
    val lang: String? = null,
    val origin: ReplyOrigin = ReplyOrigin.MANUAL,
    val turnId: String? = null,
    /** Set at `turn_end` on the turn's last AUTO read — finishing it arms the hands-free loop. */
    var turnFinal: Boolean = false,
)

/**
 * `turn_end` resolution behind [ReplySpeaker.markTurnFinal]: the last
 * AUTO item of [turnId] still queued or in flight is flagged
 * ([TurnFinalMark.PENDING]); when the turn's last enqueued read already
 * ran to the end ([lastEnqueued] is [lastRead]) the reopen is owed
 * immediately ([TurnFinalMark.READ]); a cut or dropped read owes
 * nothing ([TurnFinalMark.NONE]).
 */
internal fun resolveTurnFinal(
    turnId: String,
    queued: List<ReplyItem>,
    current: ReplyItem?,
    lastRead: ReplyItem?,
    lastEnqueued: ReplyItem?,
): TurnFinalMark {
    val live = queued.lastOrNull { it.origin == ReplyOrigin.AUTO && it.turnId == turnId }
        ?: current?.takeIf { it.origin == ReplyOrigin.AUTO && it.turnId == turnId }
    return when {
        live != null -> {
            live.turnFinal = true
            TurnFinalMark.PENDING
        }
        lastEnqueued != null && lastEnqueued === lastRead -> TurnFinalMark.READ
        else -> TurnFinalMark.NONE
    }
}

/**
 * One speech queue for status phrases ("Sent", "Error, …") and the agent's
 * replies, so they never talk over each other. Status phrases jump ahead of
 * replies. Nothing is spoken while a take is being recorded: items wait and
 * start when it ends. Uses the engine, voice, rate and output saved by the
 * Text to speech / Voice screens. [scope] must run on the main thread.
 */
class ReplySpeaker(context: Context, private val scope: CoroutineScope) {

    private val prefs = TtsPrefs(context)
    private val controller = TtsController(context, scope)
    private var engine: String? = prefs.engine.also { controller.init(it) }
    private val queue = ArrayDeque<ReplyItem>()
    private val wake = Channel<Unit>(Channel.CONFLATED)
    private var loop: Job? = null
    /** The item being spoken right now — a take pauses it to resume it later. */
    private var current: ReplyItem? = null
    /** The latest AUTO read enqueued per open turn — `turn_end` resolves the arming one. */
    private val lastAutoByTurn = HashMap<String, ReplyItem>()
    /** The last AUTO item read to the end — a `turn_end` can land after the read it names. */
    private var lastRead: ReplyItem? = null

    private val _speaking = MutableStateFlow(false)
    val speaking: StateFlow<Boolean> = _speaking.asStateFlow()

    private val _pending = MutableStateFlow(false)
    /**
     * Something is queued to be said or mid-utterance — true from the moment
     * an item is enqueued, through the engine's init wait, until it finishes.
     * The hands-free loop reads it via the service state so a queued reply
     * holds the mic shut even before the first frame of speech.
     */
    val pending: StateFlow<Boolean> = _pending.asStateFlow()

    /** Chat message being read right now, so a tap on it can stop the reading. */
    private val _speakingMessageId = MutableStateFlow<Long?>(null)
    val speakingMessageId: StateFlow<Long?> = _speakingMessageId.asStateFlow()

    /** Called when a reply starts being read (to mark it as spoken). */
    var onReplyStarted: (Long) -> Unit = {}

    /**
     * Called when an [ReplyOrigin.AUTO] item actually begins playing —
     * manual reads and status phrases don't count. Fires after every
     * suppression path (muted, music mode, blank text, engine not
     * ready), so it only ever means speech is really happening; the
     * hands-free loop's rearm keys off it.
     */
    var onAutoReplySpoken: () -> Unit = {}

    /**
     * Called when the turn's LAST auto read — flagged by
     * [markTurnFinal] at `turn_end` — runs to completion: the only
     * reply event that owes the hands-free mic a reopen. A read cut
     * short (shush, take, mute) never completes; manual reads never
     * reach here.
     */
    var onTurnEndReplyRead: () -> Unit = {}

    /**
     * Music mode: nothing is spoken — replies and status phrases stay
     * visible in the chat; speaking would grab the call link and kill
     * the music. Only [interrupt] breaks through.
     */
    var musicMode = false

    /**
     * The app's global mute: nothing is spoken — every call drops instead
     * of queueing, [interrupt] included; turning it on cuts whatever is
     * queued or in flight. The chat is unaffected.
     */
    var muted = false
        set(value) {
            field = value
            if (value) stopAll()
        }

    /** Text of the last reply read or queued, for "repeat". */
    var lastReply: String? = null
        private set

    /** Chat message of [lastReply]. */
    private var lastReplyId: Long? = null

    /** Detected language of [lastReply], so "repeat" speaks it the same way. */
    private var lastReplyLang: String? = null

    init {
        loop = scope.launch { run() }
    }

    /** A short status phrase; goes ahead of queued replies. */
    fun status(text: String) {
        if (musicMode || muted) return
        val firstReply = queue.indexOfFirst { !it.status }
        if (firstReply < 0) queue.addLast(ReplyItem(text, true, null)) else queue.add(firstReply, ReplyItem(text, true, null))
        syncPending()
        wake.trySend(Unit)
    }

    /**
     * An agent reply, already cleaned for speech; [lang] is its
     * server-detected language. [origin] records who asked for the
     * read: [ReplyOrigin.AUTO] replies carry the turn's [turnId] so
     * `turn_end` ([markTurnFinal]) can flag the last one — only its
     * completion owes the hands-free mic a reopen.
     */
    fun reply(
        text: String,
        messageId: Long?,
        lang: String? = null,
        origin: ReplyOrigin = ReplyOrigin.MANUAL,
        turnId: String? = null,
    ) {
        if (text.isBlank() || musicMode || muted) return
        lastReply = text
        lastReplyId = messageId
        lastReplyLang = lang
        val item = ReplyItem(text, false, messageId, lang, origin, turnId)
        if (origin == ReplyOrigin.AUTO && turnId != null) lastAutoByTurn[turnId] = item
        queue.addLast(item)
        syncPending()
        wake.trySend(Unit)
    }

    /**
     * The music-mode interruption — the one item that speaks even under
     * [musicMode]: cuts whatever is queued or in flight and goes first.
     */
    fun interrupt(text: String) {
        if (text.isBlank() || muted) return
        // Clear and enqueue in one pending state: a "nothing pending" dip
        // in between would look like the queue drained, and the service's
        // watcher would run the deferred music-enter teardown early.
        queue.clear()
        stopCurrent()
        lastAutoByTurn.clear() // everything queued was cut — nothing of it may arm
        lastReply = text
        lastReplyId = null
        lastReplyLang = null
        queue.addFirst(ReplyItem(text, false, null, origin = ReplyOrigin.AUTO))
        syncPending()
        wake.trySend(Unit)
    }

    /** Reads the last reply again, before anything else queued. */
    fun repeat(): Boolean {
        if (musicMode || muted) return false
        val text = lastReply ?: return false
        stopCurrent()
        // A user-initiated reread — MANUAL even when the source reply
        // was AUTO: repeating the turn's last read must not re-arm.
        queue.addFirst(ReplyItem(text, false, lastReplyId, lastReplyLang))
        syncPending()
        wake.trySend(Unit)
        return true
    }

    /** Stops the current speech and forgets everything queued. */
    fun stopAll() {
        queue.clear()
        stopCurrent()
        // Nothing queued survives a shush — a turn's end later finds
        // no live read to arm.
        lastAutoByTurn.clear()
        syncPending()
    }

    /**
     * A take starts: pause the current item — it resumes from the start of
     * the sentence it reached once the take ends ([run] waits for it).
     * TextToSpeech has no pause, so the remainder is re-queued and re-spoken.
     */
    fun pauseForTake() {
        val item = current
        // Read the position before stop() clears the spoken range.
        val cut = controller.spokenOffset()
        stopCurrent()
        if (item == null) return
        val rest = resumeFrom(item.text, cut)
        if (rest.isNotBlank()) {
            val remainder = item.copy(text = rest)
            // The remainder stands in for the paused read — its flags
            // (turnId, turnFinal) ride along, and `turn_end` marks it.
            if (item.turnId != null && lastAutoByTurn[item.turnId] === item) {
                lastAutoByTurn[item.turnId] = remainder
            }
            queue.addFirst(remainder)
        }
        syncPending()
    }

    /** The chat reset (env/conversation change, reconnect): the bubble
     * being read no longer exists — drop its id without touching the audio. */
    fun forgetMessage() {
        _speakingMessageId.value = null
        lastAutoByTurn.clear()
        lastRead = null
    }

    /** Cuts the in-flight item now (the speaking coroutine cleans up as it wakes). */
    private fun stopCurrent() {
        _speakingMessageId.value = null
        // A cut item never completes: its turn's end owes the mic nothing.
        current = null
        controller.stop()
    }

    /** The queued-or-speaking signal the hands-free loop's gate consumes. */
    private fun syncPending() {
        _pending.value = queue.isNotEmpty() || current != null || _speaking.value
    }

    /**
     * `turn_end` resolves the turn's last auto read: still queued or in
     * flight it is flagged so its completion owes the mic a reopen; a
     * read that already ran to the end owes it now; a cut or dropped
     * read owes nothing. The hands-free rule — only a turn's LAST auto
     * read finishing may reopen the mic; a manual read never does.
     */
    fun markTurnFinal(turnId: String) {
        val mark = resolveTurnFinal(turnId, queue.toList(), current, lastRead, lastAutoByTurn.remove(turnId))
        if (mark == TurnFinalMark.READ) onTurnEndReplyRead()
    }

    /** A turn ended with its last read cut or never enqueued — nothing of it may arm the loop. */
    fun dropTurn(turnId: String?) {
        lastAutoByTurn.remove(turnId)
    }

    fun shutdown() {
        loop?.cancel()
        queue.clear()
        lastAutoByTurn.clear()
        controller.shutdown()
        syncPending()
    }

    private suspend fun run() {
        while (true) {
            if (queue.isEmpty()) wake.receive()
            ServiceStatus.state.first { !it.recording }
            val item = queue.removeFirstOrNull() ?: continue
            speak(item)
        }
    }

    private suspend fun speak(item: ReplyItem) {
        // Current from the dequeue, before the engine's init wait, so the
        // pending signal never opens a gap where the loop could take the mic.
        current = item
        syncPending()
        if (prefs.engine != engine) { // changed in the Voice screen meanwhile
            engine = prefs.engine
            controller.init(engine)
        }
        val ready = withTimeoutOrNull(INIT_TIMEOUT_MS) {
            controller.state.first { it.initStatus != InitStatus.INITIALIZING }
        }
        if (ready?.initStatus != InitStatus.READY) {
            EventLog.error(tag = EventLog.AUDIO, message = "blue: TTS not ready, could not say \"${item.text.take(40)}\"")
            current = null
            syncPending()
            return
        }
        // A legacy single-voice pick folds into the per-language map once
        // the voices list can name its language; until then it stays a
        // global fallback for every reply.
        prefs.voice?.let { legacy ->
            ready.voices.firstOrNull { it.name == legacy }?.let {
                prefs.setVoiceFor(it.locale.language, it.name)
            }
        }
        val mapped = TtsController.langCode(item.lang)?.let(prefs.voices::get) ?: prefs.voice
        val voice = controller.pickVoice(item.lang, mapped)
        // While the headset is on the call link, only call audio reaches
        // it — one shared decision for every spoken item.
        val output = OutputUsage.resolve(prefs.output, CallLink.active)
        item.messageId?.let(onReplyStarted)
        if (item.origin == ReplyOrigin.AUTO && !item.status) onAutoReplySpoken()
        _speaking.value = true
        _speakingMessageId.value = item.messageId
        try {
            controller.speak(item.text, voice, prefs.rate, prefs.pitch, output, item.lang)
            // Done, stopped (a take started, stop / repeat), or stuck: a generous ceiling per character.
            withTimeoutOrNull(MAX_SPEECH_MS + item.text.length * MS_PER_CHAR) {
                controller.state.first { !it.speaking }
            }
        } finally {
            // Still current → the utterance ran its course; a cut
            // (stop / take / mute / repeat) nulled it first and counts
            // as dropped, never as a finished read.
            val finished = current === item
            current = null
            _speaking.value = false
            _speakingMessageId.value = null
            syncPending()
            if (finished && item.origin == ReplyOrigin.AUTO) {
                lastRead = item
                // The turn's last auto read completing owes the mic a reopen.
                if (item.turnFinal) onTurnEndReplyRead()
            }
        }
    }

    companion object {
        private const val INIT_TIMEOUT_MS = 5_000L
        private const val MAX_SPEECH_MS = 30_000L
        private const val MS_PER_CHAR = 150L

        /**
         * What remains of [text] to speak after a pause at offset [cut]: from
         * the start of the sentence holding it. 0 (the engine reported no
         * range) means the whole text is spoken again.
         */
        fun resumeFrom(text: String, cut: Int): String {
            if (cut <= 0) return text
            val sentences = BreakIterator.getSentenceInstance()
            sentences.setText(text)
            var start = 0
            var boundary = sentences.next()
            while (boundary != BreakIterator.DONE && boundary <= cut) {
                start = boundary
                boundary = sentences.next()
            }
            return text.substring(start).trimStart()
        }
    }
}
