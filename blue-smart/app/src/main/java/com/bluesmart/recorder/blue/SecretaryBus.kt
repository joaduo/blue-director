package com.bluesmart.recorder.blue

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import com.bluesmart.recorder.log.EventLog
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import org.json.JSONObject
import java.util.concurrent.TimeUnit

/** Connection to the secretary's event bus, as shown by the status dot. */
enum class BusState { OFFLINE, CONNECTING, CONNECTED }

/**
 * Keeps one WebSocket to `{base}/agent/events` open while blue mode is on:
 * hello on open, reconnect with backoff (1 s … 60 s, at once when the
 * network comes back). The socket carries live events only; each
 * (re)connect starts with a `hello_ack` snapshot, and the listener catches
 * up over REST (docs/reference/event-bus.md).
 *
 * Callbacks run on [scope]'s dispatcher (the main thread), in arrival order.
 */
class SecretaryBus(
    context: Context,
    private val scope: CoroutineScope,
    private val baseUrl: () -> String,
    private val clientId: String,
    private val listener: Listener,
    /** The pinned focus ref announced in every hello; null = coupled. */
    private val focus: () -> String? = { null },
) {

    interface Listener {
        fun onBusState(state: BusState, error: String?)
        fun onBusEvent(event: BusEvent)
    }

    private val client = OkHttpClient.Builder()
        .pingInterval(PING_SECONDS, TimeUnit.SECONDS)
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()
    private val connectivity = context.getSystemService(ConnectivityManager::class.java)
    private val authPrefs = BluePrefs(context)
    private val incoming = Channel<String>(Channel.UNLIMITED)
    private val wake = Channel<Unit>(Channel.CONFLATED)

    private var loop: Job? = null
    private var pump: Job? = null
    private val sends = PendingSends()

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            wake.trySend(Unit) // includes Tailscale's VPN coming back up
        }
    }

    fun start() {
        if (loop != null) return
        pump = scope.launch { for (raw in incoming) handle(raw) }
        loop = scope.launch { connectLoop() }
        try {
            connectivity?.registerDefaultNetworkCallback(networkCallback)
        } catch (e: Exception) {
            EventLog.error("bus: no network callback (${e.message})")
        }
    }

    fun stop() {
        try {
            connectivity?.unregisterNetworkCallback(networkCallback)
        } catch (_: Exception) {
        }
        loop?.cancel()
        loop = null
        pump?.cancel()
        pump = null
        sends.reset()?.close(1000, "service stopped")
        listener.onBusState(BusState.OFFLINE, null)
    }

    /** The server URL or env changed: drop the socket and connect again. */
    fun restart() {
        sends.reset()?.close(1000, "server changed")
        wake.trySend(Unit)
    }

    /**
     * Sends a client message (`prompt`, `focus`, `interrupt`, …): written
     * at once when connected, queued behind the `hello` while the socket
     * is still CONNECTING — the server attributes nothing that lands
     * before it. False while OFFLINE; the caller's fallback decides.
     */
    fun send(message: JSONObject): Boolean = sends.send(message.toString())

    private suspend fun connectLoop() {
        var failures = 0
        while (scope.isActive) {
            val base = baseUrl()
            if (base.isEmpty()) {
                listener.onBusState(BusState.OFFLINE, "no server URL")
                wake.receive()
                continue
            }
            listener.onBusState(BusState.CONNECTING, null)
            val closed = CompletableDeferred<String?>()
            val opened = CompletableDeferred<Unit>()
            val request = try {
                // Basic auth on the handshake: the settings
                // credentials (user + stored H1).
                Request.Builder().url(wsUrl(base)).apply {
                    authPrefs.authHeader()?.let { header("Authorization", it) }
                }.build()
            } catch (e: IllegalArgumentException) {
                listener.onBusState(BusState.OFFLINE, "bad server URL")
                wake.receive()
                continue
            }
            val ws = client.newWebSocket(request, object : WebSocketListener() {
                override fun onOpen(webSocket: WebSocket, response: Response) {
                    sends.opened(webSocket, helloMessage(clientId, focus()).toString())
                    opened.complete(Unit)
                }

                override fun onMessage(webSocket: WebSocket, text: String) {
                    incoming.trySend(text)
                }

                override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                    webSocket.close(1000, null)
                    closed.complete(null)
                }

                override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                    sends.closed(webSocket)
                    // The auth gate rejects the handshake with 4401.
                    closed.complete(
                        if (code == 4401) "authentication required"
                        else null
                    )
                }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                    sends.closed(webSocket)
                    val code = response?.code
                    closed.complete(
                        when (code) {
                            null -> t.message ?: t.javaClass.simpleName
                            401 -> "authentication required (HTTP 401)"
                            404, 502 -> "server not found (HTTP $code)"
                            403 -> "refused (HTTP 403)"
                            else -> "HTTP $code"
                        }
                    )
                }
            })
            sends.attach(ws)
            val connected = select {
                opened.onAwait { true }
                closed.onAwait { false }
            }
            var error: String? = null
            if (connected) {
                failures = 0
                listener.onBusState(BusState.CONNECTED, null)
                EventLog.add("bus: connected")
                error = closed.await()
                if (error == null) EventLog.add("bus: disconnected") else EventLog.error("bus: disconnected — $error")
            } else {
                error = closed.await()
                EventLog.error("bus: connect failed — $error")
            }
            sends.closed(ws)
            listener.onBusState(BusState.OFFLINE, error)
            // Backoff, cut short when the network comes back or the server changes.
            val wait = (BACKOFF_START_MS shl failures.coerceAtMost(6)).coerceAtMost(BACKOFF_MAX_MS)
            failures++
            withTimeoutOrNull(wait) { wake.receive() }
            // A wake from restart() must not leave a stale signal behind.
            wake.tryReceive()
        }
    }

    private fun handle(raw: String) {
        val event = BusEvent.parse(raw) ?: return
        listener.onBusEvent(event)
    }

    companion object {
        /**
         * The mobile hello: identity plus the restored focus — announced
         * here, not after, so the pin holds before the first prompt.
         * `focus.conversation` null = coupled.
         */
        fun helloMessage(clientId: String, focus: String?): JSONObject =
            JSONObject()
                .put("type", "hello")
                .put("client", "mobile")
                .put("client_id", clientId)
                .put("focus", JSONObject().put("conversation", focus ?: JSONObject.NULL))

        /** `{type:"focus", conversation}` — pin a ref, or null to couple again. */
        /** `{type:"focus"}`: pin [focus], or couple (null) — [current], what the phone shows as it couples, lets the server apply the leader rule (docs/reference/event-bus.md §11). */
        fun focusMessage(focus: String?, current: String? = null): JSONObject =
            JSONObject().put("type", "focus").put("conversation", focus ?: JSONObject.NULL).apply {
                if (focus == null && current != null) put("current", current)
            }

        private const val PING_SECONDS = 30L
        private const val BACKOFF_START_MS = 1_000L
        private const val BACKOFF_MAX_MS = 60_000L

        /** `https://host:8443` → `wss://host:8443/agent/events`. */
        fun wsUrl(base: String): String {
            val ws = when {
                base.startsWith("https://") -> "wss://" + base.removePrefix("https://")
                base.startsWith("http://") -> "ws://" + base.removePrefix("http://")
                else -> base
            }
            return "$ws/agent/events"
        }
    }
}
