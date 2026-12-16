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
 * whole draft ("dictate & send"); hands-free, a queued send without the
 * field, or no field at all send just the take's text; anything else
 * lands in the field at the cursor.
 */
internal fun resolveTakeEnd(
    handsFree: Boolean,
    sendOnTakeEnd: Boolean,
    composerVisible: Boolean,
): TakeEnd = when {
    sendOnTakeEnd && composerVisible -> TakeEnd.SEND_DRAFT
    handsFree || sendOnTakeEnd || !composerVisible -> TakeEnd.SEND_TAKE
    else -> TakeEnd.INSERT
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
