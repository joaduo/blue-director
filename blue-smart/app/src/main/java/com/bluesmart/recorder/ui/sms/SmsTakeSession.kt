package com.bluesmart.recorder.ui.sms

/** What a finished take does with its text — the take-end resolution. */
internal enum class TakeEnd {
    /** Land the text in the field at the cursor. */
    INSERT,
    /** Land the text in the field, then ship the whole resulting draft. */
    SEND_DRAFT,
    /** Send the take's text only — the field keeps the user's own text. */
    SEND_TAKE,
}

/**
 * The take-end rule: a queued send with the field up merges and ships the
 * whole draft ("dictate & send"); the field up on its own lands the text
 * at the cursor — a stop is always review-then-send, hands-free included;
 * with no field to land in the take's text ships alone (true eyes-free).
 * Hands-free is deliberately not an input: the composer alone decides.
 */
internal fun resolveTakeEnd(
    sendOnTakeEnd: Boolean,
    composerVisible: Boolean,
): TakeEnd = when {
    sendOnTakeEnd && composerVisible -> TakeEnd.SEND_DRAFT
    composerVisible -> TakeEnd.INSERT
    else -> TakeEnd.SEND_TAKE
}

/**
 * The session-idle window the dot believes in — mirrors the server
 * client's `session_idle_s` default of 7200s (blue-sms
 * `SESSION_IDLE_DEFAULT_S`): the phone cannot see the server's clock,
 * so a sent outbound inside this window reads as a live session.
 */
internal const val SESSION_IDLE_MS = 2L * 60 * 60 * 1000

/**
 * The session dot's color: green while the session is believed live —
 * a sent outbound inside the idle window, newer than the last explicit
 * `ses=off`. Gray when never sent, expired, or ended.
 */
internal fun sessionLive(lastSentAt: Long?, sessionEndedAt: Long, now: Long): Boolean =
    lastSentAt != null && lastSentAt > sessionEndedAt && now - lastSentAt <= SESSION_IDLE_MS
