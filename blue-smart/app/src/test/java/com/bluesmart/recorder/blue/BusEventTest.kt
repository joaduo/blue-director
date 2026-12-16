package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BusEventTest {
    @Test fun idCarriesTheUtcMillisecond() {
        val ev = BusEvent.parse("""{"id":1794900000123004,"type":"agent_message","ref":"2026-11-17#001","turn_id":"t1","text":"hi","source":"blue-smart-1","source_kind":"user"}""")!!
        assertEquals(1794900000123004L, ev.id)
        assertEquals(1794900000123L, ev.idMillis)
        assertEquals("t1", ev.turnId)
        assertEquals("2026-11-17#001", ev.ref)
        assertEquals("user", ev.sourceKind)
        assertTrue(ev.stored)
    }

    @Test fun liveOnlyKindsAreNotStored() {
        val ev = BusEvent.parse("""{"id":5,"type":"agent_chunk","turn_id":"t1","text":"h"}""")!!
        assertFalse(ev.stored)
        assertEquals("user", ev.sourceKind) // default
    }

    @Test fun quietTextFromFlagAndLeakedToken() {
        fun parse(json: String) = BusEvent.parse(json)!!
        assertNull(parse("""{"type":"agent_message","text":"hi"}""").quietText)
        assertEquals("note", parse("""{"type":"agent_message","text":"note","quiet":true}""").quietText)
        assertEquals("note", parse("""{"type":"agent_message","text":" __QUIET__  note "}""").quietText)
        assertEquals("", parse("""{"type":"agent_message","text":"__QUIET__"}""").quietText)
        assertNull(parse("""{"type":"agent_message","text":"say __QUIET__ later"}""").quietText)
    }

    @Test fun messageIndexParses() {
        assertEquals(2, BusEvent.parse("""{"type":"message_end","turn_id":"t1","n":2}""")!!.msgIndex)
        assertEquals(-1, BusEvent.parse("""{"type":"agent_message","turn_id":"t1"}""")!!.msgIndex)
    }

    @Test fun langParses() {
        assertEquals("es", BusEvent.parse("""{"type":"agent_message","text":"h","lang":"es"}""")!!.lang)
        assertEquals("und", BusEvent.parse("""{"type":"message_end","text":"h","lang":"und"}""")!!.lang)
        assertNull(BusEvent.parse("""{"type":"agent_message","text":"h"}""")!!.lang)
        assertNull(BusEvent.parse("""{"type":"agent_message","text":"h","lang":""}""")!!.lang)
    }

    @Test fun missingIdIsNull() {
        assertNull(BusEvent.parse("""{"type":"x"}""")!!.id)
    }

    @Test fun wsUrlSwapsTheScheme() {
        assertEquals("wss://h.ts.net:8443/agent/events", SecretaryBus.wsUrl("https://h.ts.net:8443"))
        assertEquals("ws://127.0.0.1:8022/agent/events", SecretaryBus.wsUrl("http://127.0.0.1:8022"))
    }

    @Test fun mergeOfferEventParses() {
        fun offer(json: String) = mergeOfferFor(BusEvent.parse(json)!!)
        val ok = offer(
            """{"id":1794900000123004,"type":"merge_offer","ref":"2026-11-17#001","blue_id":"b-1","dispatch_id":"d-1","checkout":"/checkouts/proj-2","checkout_name":"proj-2"}""",
        )!!
        assertEquals("b-1", ok.blueId)
        assertEquals("d-1", ok.dispatchId)
        assertEquals("/checkouts/proj-2", ok.checkout)
        assertEquals("proj-2", ok.checkoutName)
        // The offer event's id is its age — the merge-status expiry input.
        assertEquals(1794900000123004L, ok.offerId)
        assertEquals("pending", ok.status)
        // Optional fields absent → null labels, still an offer.
        val bare = offer("""{"type":"merge_offer","blue_id":"b-2"}""")!!
        assertNull(bare.checkout)
        assertNull(bare.checkoutName)
        assertNull(bare.dispatchId)
        assertEquals(0L, bare.offerId)
        // Other event types and a missing blue_id offer nothing.
        assertNull(offer("""{"type":"agent_finished","blue_id":"b-3","exit_kind":"turn_result"}"""))
        assertNull(offer("""{"type":"merge_offer"}"""))
    }

    @Test fun mergeOfferIsStoredAndChatted() {
        val ev = BusEvent.parse("""{"type":"merge_offer","blue_id":"b-1"}""")!!
        assertTrue(ev.stored)
        assertTrue("merge_offer" in BusEvent.CHAT_KINDS)
    }
}
