package com.bluesmart.recorder.blue

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class PromptQueueTest {

    private val queue = PromptQueue()

    private fun prompt(turnId: String, ref: String? = "conv-a", position: Int = 1) =
        QueuedPrompt(turnId, ref, "text of $turnId", "src", "user", position, at = 100)

    @Test fun queuedPromptsGroupByConversation() {
        queue.add(prompt("a1"))
        queue.add(prompt("a2", position = 2))
        queue.add(prompt("b1", ref = "conv-b"))
        assertEquals(listOf("a1", "a2"), queue.forRef("conv-a").map { it.turnId })
        assertEquals(listOf("b1"), queue.forRef("conv-b").map { it.turnId })
        assertTrue(queue.forRef("conv-c").isEmpty())
        assertEquals(setOf("a1", "a2", "b1"), queue.turnIds())
    }

    /** The same turn id re-queued elsewhere replaces its entry — it waits once. */
    @Test fun requeuingMovesToTheNewRef() {
        queue.add(prompt("a1"))
        queue.add(prompt("a1", ref = "conv-b"))
        assertTrue(queue.forRef("conv-a").isEmpty())
        assertEquals(listOf("a1"), queue.forRef("conv-b").map { it.turnId })
    }

    @Test fun aPromptLeavesTheQueueOnce() {
        queue.add(prompt("a1"))
        assertEquals("a1", queue.remove("a1")?.turnId)
        assertNull(queue.remove("a1"))
        assertNull(queue.find("a1"))
        assertTrue(queue.turnIds().isEmpty())
    }

    /** The hello_ack `queued` map replaces everything — like open_turns, it is the truth. */
    @Test fun theSnapshotIsAuthoritative() {
        queue.add(prompt("stale"))
        val json = JSONObject(
            """{
            "conv-a": [
                {"turn_id": "a1", "text": "one", "source": "s", "source_kind": "user", "queued_at": 10000},
                {"turn_id": "a2", "text": "two", "queued_at": 11000}
            ],
            "conv-b": [{"turn_id": "b1", "text": "three", "queued_at": 12000}]
            }""",
        )
        queue.applySnapshot(json, clockOffset = 250)
        assertEquals(listOf("a1", "a2"), queue.forRef("conv-a").map { it.turnId })
        assertEquals(listOf(1, 2), queue.forRef("conv-a").map { it.position })
        assertEquals(listOf("b1"), queue.forRef("conv-b").map { it.turnId })
        assertNull(queue.find("stale"))
        // queued_at arrives in server UTC and shifts to phone time
        assertEquals(10_000L - 250L, queue.find("a1")!!.at)
        assertEquals("user", queue.find("a2")!!.sourceKind) // absent → user
    }

    @Test fun anEmptySnapshotClearsEverything() {
        queue.add(prompt("a1"))
        queue.applySnapshot(JSONObject())
        assertTrue(queue.turnIds().isEmpty())
        queue.add(prompt("a2"))
        queue.applySnapshot(null)
        assertTrue(queue.turnIds().isEmpty())
    }
}
