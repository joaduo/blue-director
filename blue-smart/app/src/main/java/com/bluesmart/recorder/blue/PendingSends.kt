package com.bluesmart.recorder.blue

import okhttp3.WebSocket

/**
 * The CONNECTING-window gate behind [SecretaryBus.send]. The socket is
 * assigned the moment `newWebSocket` returns, and OkHttp quietly queues
 * frames written before `onOpen` — a `prompt` written then overtakes the
 * `hello` and reaches the server attributed to nobody (source `"ws"`, no
 * speaker assigned; docs/reference/event-bus.md §4). While an attempt is
 * in flight ([attach]ed, not yet [opened]) sends queue here instead;
 * [opened] flushes them in order right after the hello. OFFLINE sends
 * (no attempt in flight, backoff) still fail, so the callers keep their
 * HTTP/log-and-drop fallbacks. The queue survives a failed attempt — it
 * flushes on the next one — and is dropped only by [reset] (bus stopped
 * or endpoint changed: it was meant for the previous server).
 */
internal class PendingSends {

    private val lock = Any()
    private var socket: WebSocket? = null // the attempt in flight, open or not
    private var ready: WebSocket? = null  // the attempt whose hello already went out
    private val pending = ArrayDeque<String>()

    /** A connect attempt started ([ws] not open yet): sends queue until [opened]. */
    fun attach(ws: WebSocket) = synchronized(lock) {
        socket = ws
        // [opened] may have beaten this attach — then the hello is out already.
        if (ready !== ws) ready = null
    }

    /**
     * `onOpen`: the hello goes out first, then everything queued — one
     * ordered burst. A stale socket opening behind a newer [attach] gets
     * its hello only; the queue stays pinned to the current attempt.
     */
    fun opened(ws: WebSocket, hello: String) = synchronized(lock) {
        ws.send(hello)
        if (socket == null || socket === ws) {
            socket = ws
            ready = ws
            while (pending.isNotEmpty()) ws.send(pending.removeFirst())
        }
    }

    /**
     * [ws] closed or failed: sends are offline again until the next
     * [attach]; what was queued carries over to that attempt.
     */
    fun closed(ws: WebSocket) = synchronized(lock) {
        if (socket === ws) socket = null
        if (ready === ws) ready = null
    }

    /**
     * The bus stops or the endpoint changed: drops the attempt and every
     * send queued for it. Returns the socket to close, if any.
     */
    fun reset(): WebSocket? = synchronized(lock) {
        ready = null
        pending.clear()
        socket.also { socket = null }
    }

    /**
     * Writes [text] now when the hello already went out, queues it behind
     * the hello while CONNECTING; false when offline (no attempt in
     * flight) or the queue is full.
     */
    fun send(text: String): Boolean = synchronized(lock) {
        val open = ready
        when {
            open != null -> open.send(text)
            socket == null || pending.size >= MAX_PENDING -> false
            else -> {
                pending.addLast(text)
                true
            }
        }
    }

    private companion object {
        const val MAX_PENDING = 32
    }
}
