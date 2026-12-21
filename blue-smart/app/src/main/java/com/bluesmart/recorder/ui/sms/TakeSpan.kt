package com.bluesmart.recorder.ui.sms

/**
 * One voice take's footprint inside the composer draft. The take owns a
 * span that opens empty at the recorded insertion point: every partial
 * rewrites it, the final text replaces it once more and the bookkeeping
 * is dropped, and cancel removes it (restoring the draft it found).
 * [before]/[after] are separators picked at open time so the inserted
 * speech never glues onto the surrounding words.
 *
 * User edits while the take is live: [onUserEdit] applies edits outside
 * the span (shifting the anchor when they land before it); an edit that
 * touches the span itself freezes the take — [frozen] — and it stops
 * writing (its final text is dropped too: the user already claimed that
 * ground).
 */
class TakeSpan private constructor(
    private val before: String,
    private val after: String,
) {
    /** Offsets of the span in the draft ([end] exclusive). */
    var start: Int = 0
        private set
    var end: Int = 0
        private set
    var frozen: Boolean = false
        private set
    var cancelled: Boolean = false
        private set

    /**
     * A user edit while the take is live. [oldText]/[newText] are the draft
     * before and after. Returns true when the edit touched the span — the
     * take freezes and never writes again.
     */
    fun onUserEdit(oldText: String, newText: String): Boolean {
        if (frozen || oldText == newText) return false
        val p = commonPrefix(oldText, newText)
        val s = commonSuffix(oldText, newText, minOf(oldText.length, newText.length) - p)
        val oldEnd = oldText.length - s
        if (p < end && oldEnd > start) {
            frozen = true
            return true
        }
        if (oldEnd <= start) {
            val delta = newText.length - oldText.length
            start += delta
            end += delta
        }
        return false
    }

    /**
     * Rewrites the span as [body] (separators included — nothing is written
     * for a blank body); returns the new draft text and the cursor offset.
     * A frozen take writes nothing.
     */
    fun write(draftText: String, body: String): Pair<String, Int> {
        if (frozen) return draftText to start.coerceIn(0, draftText.length)
        val content = if (body.isBlank()) "" else before + body + after
        val lo = start.coerceIn(0, draftText.length)
        val hi = end.coerceIn(lo, draftText.length)
        val newText = draftText.replaceRange(lo, hi, content)
        start = lo
        end = lo + content.length
        return newText to end
    }

    /** Drops the span's content; returns the new draft text and the cursor offset. */
    fun remove(draftText: String): Pair<String, Int> {
        cancelled = true
        val lo = start.coerceIn(0, draftText.length)
        val hi = end.coerceIn(lo, draftText.length)
        return draftText.removeRange(lo, hi) to lo
    }

    private fun commonPrefix(a: String, b: String): Int {
        val n = minOf(a.length, b.length)
        var i = 0
        while (i < n && a[i] == b[i]) i++
        return i
    }

    private fun commonSuffix(a: String, b: String, maxLen: Int): Int {
        var i = 0
        while (i < maxLen && a[a.length - 1 - i] == b[b.length - 1 - i]) i++
        return i
    }

    companion object {
        /**
         * Opens a take at [anchor] in [draft], or null when the take should
         * not touch the draft at all (no composer on screen: the take
         * finishes untracked and its text sends).
         */
        fun open(draft: String, anchor: Int, trackDraft: Boolean): TakeSpan? {
            if (!trackDraft) return null
            val at = anchor.coerceIn(0, draft.length)
            val before = if (at > 0 && !draft[at - 1].isWhitespace()) " " else ""
            val after = if (at < draft.length && !draft[at].isWhitespace()) " " else ""
            return TakeSpan(before, after).also {
                it.start = at
                it.end = at
            }
        }
    }
}
