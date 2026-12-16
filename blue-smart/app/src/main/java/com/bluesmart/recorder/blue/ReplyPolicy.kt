package com.bluesmart.recorder.blue

/**
 * The reply-gating rules (docs/reference/event-bus.md, "Who speaks") — the pure
 * half of [BlueReplies]' `onReply` and the queue-ordering checks of its
 * send paths. No context, no clock: every input arrives as an argument.
 */
internal object ReplyPolicy {

    /**
     * Whether the turn's reply counts as ours to speak: from a catch-up
     * only our own pending turn counts; live, an unseen assignment falls
     * back to our own turn, and a seen one must target this phone —
     * with the old own turn's replies allowed only while it is latest.
     */
    fun replyOurs(
        live: Boolean,
        assignment: ReplySync.Assignment?,
        ownLatest: Boolean,
        owns: Boolean,
        clientId: String,
    ): Boolean = when {
        !live -> ownLatest // catch-up: our own pending turn only
        assignment == null -> ownLatest // assignment unseen (e.g. after a drop): our own turn is ours
        else -> assignment.target == clientId && (!owns || ownLatest)
    }

    /** Ours plus the mutes and the source gate: automated replies need their own allow. */
    fun replyAllowed(
        ours: Boolean,
        muted: Boolean,
        appMuted: Boolean,
        automated: Boolean,
        speakAutomated: Boolean,
        speakReplies: Boolean,
    ): Boolean = ours && !muted && !appMuted && if (automated) speakAutomated else speakReplies

    /** A catch-up reply older than the speak window is marked unheard, not read. */
    fun catchUpStale(live: Boolean, ageMs: Long, catchUpMinutes: Int): Boolean =
        !live && ageMs > catchUpMinutes * 60_000L

    /**
     * A turn running (or prompts waiting) in [ref] means the server queues
     * a prompt sent there — register it QUEUED already so the send →
     * `turn_queued` window can't crown it `latest`.
     */
    fun queuedBehind(tracker: TurnTracker, queuedPrompts: PromptQueue, ref: String?): Boolean =
        tracker.runningIn(ref).isNotEmpty() || queuedPrompts.forRef(ref).isNotEmpty()
}
