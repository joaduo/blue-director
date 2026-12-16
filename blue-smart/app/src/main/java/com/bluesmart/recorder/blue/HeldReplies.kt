package com.bluesmart.recorder.blue

/**
 * The speak-last hold (`blue_speak_last_only`, on by default): instead of
 * speaking each reply as it lands, the latest eligible message of every
 * open turn waits here and is released at the turn's end — the web
 * client's `st.last`. A turn that ends with nothing held speaks nothing.
 */
internal class HeldReplies {

    /** The text to speak, its chat bubble (so its "spoken" mark still lands) and its detected language. */
    data class Held(val text: String, val messageId: Long, val lang: String? = null)

    private val held = HashMap<String, Held>()

    /** [text] becomes [turnId]'s candidate — a newer eligible reply replaces the older one. */
    fun hold(turnId: String, text: String, messageId: Long, lang: String? = null) {
        held[turnId] = Held(text, messageId, lang)
    }

    /** The turn's end: what to say — null when nothing eligible was held. */
    fun flush(turnId: String): Held? = held.remove(turnId)

    /** Forgets [turnId]'s candidate without speaking (unqueued, a background end). */
    fun drop(turnId: String?) {
        held.remove(turnId)
    }

    /** Forgets every candidate — a conversation switch or a hard interrupt. */
    fun clear() = held.clear()
}
