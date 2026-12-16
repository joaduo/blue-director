package com.bluesmart.recorder.blue

import okhttp3.Request
import okhttp3.WebSocket
import okio.ByteString
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class SecretaryBusTest {

    @Test fun coupledHelloAnnouncesANullFocus() {
        val hello = SecretaryBus.helloMessage("blue-smart-ab12", null)
        assertEquals("hello", hello.getString("type"))
        assertEquals("mobile", hello.getString("client"))
        assertEquals("blue-smart-ab12", hello.getString("client_id"))
        assertTrue(hello.getJSONObject("focus").isNull("conversation"))
    }

    @Test fun pinnedHelloCarriesTheFocusRef() {
        val hello = JSONObject(SecretaryBus.helloMessage("blue-smart-ab12", "2026-11-28#003").toString())
        assertEquals("2026-11-28#003", hello.getJSONObject("focus").getString("conversation"))
    }

    @Test fun focusMessagePinsOrCouples() {
        val pin = SecretaryBus.focusMessage("2026-11-28#003")
        assertEquals("focus", pin.getString("type"))
        assertEquals("2026-11-28#003", pin.getString("conversation"))
        // Serialized as an explicit JSON null — "couple again", not "absent".
        val couple = SecretaryBus.focusMessage(null)
        assertTrue(couple.has("conversation"))
        assertTrue(couple.isNull("conversation"))
        assertTrue(couple.toString().contains("\"conversation\":null"))
    }

    // ---- PendingSends: nothing may overtake the hello ----

    /** Records what would go out on the wire, in order. */
    private class FakeSocket : WebSocket {
        val sent = ArrayList<String>()
        var closeCode: Int? = null
        override fun request(): Request = Request.Builder().url("ws://test/agent/events").build()
        override fun queueSize(): Long = sent.size.toLong()
        override fun send(text: String): Boolean = sent.add(text)
        override fun send(bytes: ByteString): Boolean = sent.add(bytes.utf8())
        override fun close(code: Int, reason: String?): Boolean {
            closeCode = code
            return true
        }
        override fun cancel() {
            closeCode = -1
        }
    }

    @Test fun sendWhileOfflineFails() {
        val sends = PendingSends()
        assertFalse(sends.send("prompt"))
    }

    @Test fun sendWhileConnectingQueuesBehindTheHello() {
        val sends = PendingSends()
        val ws = FakeSocket()
        sends.attach(ws)
        assertTrue(sends.send("prompt a"))
        assertTrue(sends.send("prompt b"))
        assertTrue(ws.sent.isEmpty()) // nothing may precede the hello
        sends.opened(ws, "hello")
        assertEquals(listOf("hello", "prompt a", "prompt b"), ws.sent)
    }

    @Test fun sendOnceOpenWritesThrough() {
        val sends = PendingSends()
        val ws = FakeSocket()
        sends.attach(ws)
        sends.opened(ws, "hello")
        assertTrue(sends.send("prompt"))
        assertEquals(listOf("hello", "prompt"), ws.sent)
    }

    @Test fun queueCarriesOverAFailedAttempt() {
        val sends = PendingSends()
        val ws1 = FakeSocket()
        sends.attach(ws1)
        sends.send("prompt")
        sends.closed(ws1)
        assertFalse(sends.send("offline prompt")) // backoff: offline again
        val ws2 = FakeSocket()
        sends.attach(ws2)
        sends.opened(ws2, "hello")
        assertEquals(listOf("hello", "prompt"), ws2.sent)
    }

    @Test fun resetDropsTheQueueAndHandsBackTheSocket() {
        val sends = PendingSends()
        val ws1 = FakeSocket()
        sends.attach(ws1)
        sends.send("prompt")
        assertSame(ws1, sends.reset())
        assertFalse(sends.send("offline prompt"))
        val ws2 = FakeSocket()
        sends.attach(ws2)
        sends.opened(ws2, "hello")
        assertEquals(listOf("hello"), ws2.sent) // never flushed into the new endpoint
    }

    @Test fun resetWithoutAnAttemptClearsOnly() {
        val sends = PendingSends()
        assertNull(sends.reset())
    }

    @Test fun aStaleCloseDoesNotDetachTheNewAttempt() {
        val sends = PendingSends()
        val ws1 = FakeSocket()
        val ws2 = FakeSocket()
        sends.attach(ws1)
        sends.attach(ws2)
        sends.closed(ws1) // the replaced attempt reports late
        assertTrue(sends.send("prompt"))
        sends.opened(ws2, "hello")
        assertEquals(listOf("hello", "prompt"), ws2.sent)
    }

    @Test fun aStaleOpenNeverFlushesTheQueue() {
        val sends = PendingSends()
        val ws1 = FakeSocket()
        val ws2 = FakeSocket()
        sends.attach(ws1)
        sends.closed(ws1)
        sends.attach(ws2)
        sends.opened(ws1, "hello") // a dead attempt's open lands late
        assertEquals(listOf("hello"), ws1.sent)
        sends.send("prompt")
        sends.opened(ws2, "hello")
        assertEquals(listOf("hello", "prompt"), ws2.sent)
    }

    @Test fun fullQueueFailsLikeOffline() {
        val sends = PendingSends()
        sends.attach(FakeSocket())
        repeat(32) { assertTrue(sends.send("prompt $it")) }
        assertFalse(sends.send("one too many"))
    }
}
