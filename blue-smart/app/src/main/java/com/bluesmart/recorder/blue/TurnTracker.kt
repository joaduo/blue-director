package com.bluesmart.recorder.blue

/**
 * State of a turn this phone started (its turn_id came back from our upload).
 *
 * SENT ─user_message→ HEARD ─agent_message→ ANSWERING ─turn_end→ DONE
 * SENT ─turn_queued→ QUEUED (waiting in its conversation's server-side
 *   queue — not running) ─user_message/speech_assign→ HEARD
 * QUEUED ─turn_end {merged, merged_into}→ DONE — the batch turn it
 *   names answers the prompt, so it is followed as an own turn
 * still running but absent from the server's open_turns on a reconnect → LOST
 * turn_end with an error or interrupted → FAILED; a notice with a reason (the
 * take had no speech) → DROPPED; a queued prompt dropped before it ran
 * (turn_unqueued) → DROPPED too
 *
 * There is no time-based expiry: a transport failure and a slow agent look
 * alike to a timer, so a turn stays pending until a real event or the
 * authoritative open_turns snapshot resolves it.
 */
enum class TurnState { SENT, HEARD, ANSWERING, QUEUED, DONE, LOST, FAILED, DROPPED;

    val running: Boolean get() = this == SENT || this == HEARD || this == ANSWERING
}

data class OwnedTurn(
    val turnId: String,
    val sentAt: Long,
    val state: TurnState = TurnState.SENT,
    val lastEventAt: Long = sentAt,
    /** Conversation the prompt was pinned to at send time; null when none was known yet. */
    val ref: String? = null,
    /** speech_assign named someone else (another client, the Mac, or none when muted). */
    val vetoed: Boolean = false,
)

/** What a bus event meant for one of our turns. */
sealed interface TurnUpdate {
    val turnId: String

    data class Heard(override val turnId: String) : TurnUpdate
    data class Queued(override val turnId: String) : TurnUpdate
    data class Reply(override val turnId: String, val vetoed: Boolean) : TurnUpdate
    data class Done(override val turnId: String) : TurnUpdate
    data class Failed(override val turnId: String, val interrupted: Boolean, val error: String?) : TurnUpdate
    data class Dropped(override val turnId: String, val reason: String?) : TurnUpdate
}

/**
 * Follows the turns this phone owns through the bus events. Pure logic (no
 * Android), driven by the caller with explicit times so it can be tested.
 */
class TurnTracker(private val clientId: String) {

    private val turns = LinkedHashMap<String, OwnedTurn>()

    val all: List<OwnedTurn> get() = turns.values.toList()

    /**
     * The own turn that counts for speech and status: the most recently
     * registered turn still running, else the most recent one not still
     * waiting in a server-side queue. Queueing is not an interruption —
     * a queued prompt never dethrones the running turn (it counts once
     * its own turn starts), and neither does a folded prompt's DONE.
     */
    val latest: OwnedTurn? get() =
        turns.values.lastOrNull { it.state.running }
            ?: turns.values.lastOrNull { it.state != TurnState.QUEUED }

    fun owns(turnId: String?): Boolean = turnId != null && turnId in turns

    fun get(turnId: String?): OwnedTurn? = turnId?.let { turns[it] }

    /** Turns still waiting for or receiving an answer. */
    fun running(): List<OwnedTurn> = turns.values.filter { it.state.running }

    /**
     * Running turns that gate [ref]'s conversation: pinned to it, or
     * unpinned (sent before the followed ref was known — conservatively
     * counted everywhere). QUEUED waits in a queue — it does not gate.
     */
    fun runningIn(ref: String?): List<OwnedTurn> =
        turns.values.filter { it.state.running && (ref == null || it.ref == null || it.ref == ref) }

    /**
     * Follows [turnId] from send time. [state] is normally SENT — pass
     * QUEUED when the prompt will wait behind a running turn (or queued
     * prompts) in its conversation, so the send → `turn_queued` window
     * can't crown it `latest` before the server confirms it.
     */
    fun register(turnId: String, now: Long, ref: String? = null, state: TurnState = TurnState.SENT) {
        turns.remove(turnId)
        turns[turnId] = OwnedTurn(turnId, now, state = state, ref = ref)
        trim()
    }

    /** The server reported the turn in a different conversation than the pin — follow its truth. */
    fun repin(turnId: String, ref: String?) {
        turns[turnId]?.let { turns[turnId] = it.copy(ref = ref) }
    }

    /** Applies [event] to the turn it names; null when it is not ours or changes nothing to report. */
    fun onEvent(event: BusEvent, now: Long): TurnUpdate? {
        val id = event.turnId ?: return null
        val turn = turns[id] ?: return null
        fun put(t: OwnedTurn) {
            turns[id] = t.copy(lastEventAt = now)
        }
        return when (event.type) {
            "user_message" -> {
                put(if (turn.state == TurnState.SENT || turn.state == TurnState.QUEUED) turn.copy(state = TurnState.HEARD) else turn)
                TurnUpdate.Heard(id)
            }
            "turn_queued" -> {
                put(turn.copy(state = TurnState.QUEUED))
                TurnUpdate.Queued(id)
            }
            "turn_unqueued" -> {
                put(turn.copy(state = TurnState.DROPPED))
                TurnUpdate.Dropped(id, "unqueued")
            }
            "speech_assign" -> {
                // Its turn started: a queued prompt is waiting no more.
                val state = if (turn.state == TurnState.QUEUED) TurnState.SENT else turn.state
                put(turn.copy(state = state, vetoed = event.string("target") != clientId))
                null
            }
            "agent_chunk" -> {
                put(turn)
                null
            }
            "agent_message", "message_end" -> {
                // A late reply revives a LOST turn: it is still worth hearing.
                put(turn.copy(state = TurnState.ANSWERING))
                TurnUpdate.Reply(id, turn.vetoed)
            }
            "turn_end" -> {
                val interrupted = event.json.optBoolean("interrupted", false)
                val error = event.string("error")
                val mergedInto = event.string("merged_into")
                when {
                    event.json.optBoolean("merged", false) && mergedInto != null && mergedInto != id -> {
                        // The prompt folded into the batch turn
                        // merged_into: resolved without a turn of its
                        // own — and that turn answers it, so it is
                        // followed as ours (moved to the back: the
                        // latest own turn). A turn we already track
                        // keeps its state; a foreign one is adopted.
                        put(turn.copy(state = TurnState.DONE))
                        val host = turns.remove(mergedInto)
                        turns[mergedInto] = (host ?: OwnedTurn(mergedInto, now, ref = turn.ref))
                            .copy(lastEventAt = now)
                        trim()
                        TurnUpdate.Done(id)
                    }
                    interrupted || error != null -> {
                        put(turn.copy(state = TurnState.FAILED))
                        TurnUpdate.Failed(id, interrupted, error)
                    }
                    else -> {
                        put(turn.copy(state = TurnState.DONE))
                        TurnUpdate.Done(id)
                    }
                }
            }
            "notice" -> {
                val reason = event.string("reason") ?: return null
                put(turn.copy(state = TurnState.DROPPED))
                TurnUpdate.Dropped(id, reason)
            }
            else -> null
        }
    }

    /**
     * After a reconnect's catch-up: running turns the server no longer has
     * open (it restarted, or they ended unseen) become LOST. Queued turns
     * resolve against the snapshot's `queued` turn ids: still waiting →
     * stays QUEUED, already started → HEARD, gone → LOST.
     */
    fun closeNotIn(open: Set<String>, queued: Set<String> = emptySet()): List<OwnedTurn> {
        val gone = mutableListOf<OwnedTurn>()
        for (t in turns.values.toList()) {
            val resolved = when {
                t.state.running && t.turnId !in open -> TurnState.LOST
                t.state == TurnState.QUEUED && t.turnId in open -> TurnState.HEARD
                t.state == TurnState.QUEUED && t.turnId !in queued -> TurnState.LOST
                else -> null
            } ?: continue
            val updated = t.copy(state = resolved)
            turns[t.turnId] = updated
            if (resolved == TurnState.LOST) gone += updated
        }
        return gone
    }

    fun clear() = turns.clear()

    /** Keeps [MAX_TURNS], dropping finished turns first, then the oldest. */
    private fun trim() {
        while (turns.size > MAX_TURNS) {
            val victim = turns.values.firstOrNull { !it.state.running && it.state != TurnState.QUEUED }
                ?: turns.values.first()
            turns.remove(victim.turnId)
        }
    }

    companion object {
        const val MAX_TURNS = 20
    }
}
