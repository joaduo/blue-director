package com.bluesmart.recorder.blue

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Before
import org.junit.Test

class BlueChatTest {

    @Before fun setUp() {
        BlueChat.reset("test")
        BlueChat.viewing = true // unread counts are not under test
    }

    /** A quiet message is its own complete bubble and leaves the open stream alone. */
    @Test fun aQuietMessageIsItsOwnBubble() {
        BlueChat.appendChunk("t1", "streaming", 1, own = true)
        val id = BlueChat.addQuiet("note", 2, "t1", own = true, n = 1)
        val msg = BlueChat.message(id)!!
        assertTrue(msg.quiet)
        assertTrue(msg.final)
        assertEquals("note", msg.text)
        assertEquals(2, BlueChat.state.value.messages.size)
    }

    /** The streamed bubble is complete at the boundary, without waiting for turn_end. */
    @Test fun aMidTurnBoundaryClosesTheBubble() {
        BlueChat.appendChunk("t1", "hel", 1, own = true)
        BlueChat.appendChunk("t1", "lo", 2, own = true)
        val id = BlueChat.closeBoundary("t1", "hello", n = 0, at = 3, own = true)
        assertNotNull(id)
        val msg = BlueChat.message(id!!)!!
        assertTrue(msg.final)
        assertEquals("hello", msg.text)
        assertEquals(0, msg.msgIndex)
        assertEquals(1, BlueChat.state.value.messages.size)
    }

    /** Every boundary of the turn closes its own message: the next chunk starts a new bubble. */
    @Test fun aSecondBoundaryGetsItsOwnBubble() {
        val first = BlueChat.closeBoundary("t1", "one", 0, 1, own = false)
        BlueChat.appendChunk("t1", "tw", 2, own = false)
        val second = BlueChat.closeBoundary("t1", "two", 1, 3, own = false)
        assertNotNull(first)
        assertNotNull(second)
        assertFalse(first == second)
        val messages = BlueChat.state.value.messages
        assertEquals(2, messages.size)
        assertTrue(messages.all { it.final })
        assertEquals(listOf("one", "two"), messages.map { it.text })
    }

    /** A boundary with no streamed chunks still renders the complete message. */
    @Test fun aBoundaryWithoutChunksRendersTheMessage() {
        val id = BlueChat.closeBoundary("t1", "whole", n = 0, at = 1, own = false)
        assertNotNull(id)
        val msg = BlueChat.message(id!!)!!
        assertTrue(msg.final)
        assertEquals("whole", msg.text)
    }

    /** The stored agent_message echo updates the text in place — render once, speak once. */
    @Test fun theStoredEchoFillsTheBoundaryBubble() {
        val id = BlueChat.closeBoundary("t1", "hel", n = 0, at = 1, own = false)!!
        assertEquals(id, BlueChat.confirmReply("t1", n = 0, text = "hello!"))
        assertEquals("hello!", BlueChat.message(id)!!.text)
        assertEquals(1, BlueChat.state.value.messages.size)
        assertNull(BlueChat.confirmReply("t1", n = 0, text = "hello!")) // an echo confirms once
    }

    /** When nothing is pending the echo renders on its own (the ordinary stored reply). */
    @Test fun anEchoWithoutABoundaryRendersNormally() {
        val id = BlueChat.finishReply("t1", "done", at = 1, own = false, n = 0)
        assertTrue(BlueChat.message(id)!!.final)
        assertEquals(0, BlueChat.message(id)!!.msgIndex)
        assertNull(BlueChat.confirmReply("t1", n = 0, text = "done"))
    }

    /**
     * The buffered-echo race: a stored agent_message can be applied before
     * its live boundary (catch-up merge). The late boundary must not add
     * a second bubble — it just drops a stray stream of the same message.
     */
    @Test fun aBoundaryLateOfItsEchoDoesNotDuplicate() {
        BlueChat.finishReply("t1", "done", at = 1, own = false, n = 0)
        BlueChat.appendChunk("t1", "don", at = 2, own = false) // stray partial
        assertNull(BlueChat.closeBoundary("t1", "done", n = 0, at = 3, own = false))
        val messages = BlueChat.state.value.messages
        assertEquals(1, messages.size)
        assertTrue(messages[0].final)
        assertEquals("done", messages[0].text)
    }

    /** Same text twice in one turn is still two messages: the ordinal pairs them. */
    @Test fun identicalMessagesPairByOrdinal() {
        BlueChat.finishReply("t1", "ok", at = 1, own = false, n = 0)
        assertNotNull(BlueChat.closeBoundary("t1", "ok", n = 1, at = 2, own = false))
        assertEquals(2, BlueChat.state.value.messages.size)
    }

    /** Without an ordinal the boundary falls back to text pairing. */
    @Test fun withoutAnOrdinalEchoesPairByText() {
        BlueChat.finishReply("t1", "ok", at = 1, own = false)
        assertNull(BlueChat.closeBoundary("t1", "  ok\n", n = -1, at = 2, own = false))
        assertEquals(1, BlueChat.state.value.messages.size)
    }

    /** turn_end is the safety net: a still-streaming bubble can no longer complete. */
    @Test fun turnEndForceClosesABubbleLeftStreaming() {
        BlueChat.appendChunk("t1", "hal", at = 1, own = false)
        BlueChat.endReply("t1")
        val msg = BlueChat.state.value.messages.single()
        assertTrue(msg.final)
        assertEquals("hal", msg.text)
    }

    /** An interrupted turn's empty bubble shows it was cut off. */
    @Test fun anInterruptedTurnEndFillsAnEmptyBubble() {
        BlueChat.appendChunk("t1", "", at = 1, own = false)
        BlueChat.endReply("t1", interrupted = true)
        val msg = BlueChat.state.value.messages.single()
        assertTrue(msg.final)
        assertEquals("(interrupted)", msg.text)
    }

    /** A failed turn's empty bubble carries the error text. */
    @Test fun aFailedTurnEndFillsAnEmptyBubbleWithTheError() {
        BlueChat.appendChunk("t1", "", at = 1, own = false)
        BlueChat.endReply("t1", error = "boom")
        assertEquals("boom", BlueChat.state.value.messages.single().text)
    }

    /** turn_end forgets a pending echo so a stray late echo can still render. */
    @Test fun anEchoAfterTurnEndRendersOnItsOwn() {
        BlueChat.closeBoundary("t1", "one", n = 0, at = 1, own = false)
        BlueChat.endReply("t1")
        assertNull(BlueChat.confirmReply("t1", n = 0, text = "one"))
        val id = BlueChat.finishReply("t1", "one", at = 2, own = false, n = 0)
        assertTrue(BlueChat.message(id)!!.final)
    }

    /**
     * Queued prompts render as user bubbles pinned to the tail, behind the
     * running conversation: a rebuild replaces them wholesale — whatever
     * left the queue disappears, and traffic that arrived meanwhile keeps
     * its place ahead of them.
     */
    @Test fun queuedPromptsSitAtTheTailAndRebuild() {
        BlueChat.addUser("hi", 1, "t0", "src", own = true, origin = null)
        val items = listOf(
            QueuedPrompt("q1", "conv-a", "first", "src", "user", 1, at = 2),
            QueuedPrompt("q2", "conv-a", "second", "src", "user", 2, at = 3),
        )
        BlueChat.setQueued(items) { it == "q1" }
        var messages = BlueChat.state.value.messages
        assertEquals(3, messages.size)
        assertEquals(listOf("q1", "q2"), messages.drop(1).map { it.turnId })
        assertTrue(messages[1].queued && messages[1].own && messages[1].queuePosition == 1)
        assertTrue(messages[2].queued && !messages[2].own)
        // q1's turn started: only q2 waits — a live message lands ahead of it
        BlueChat.setQueued(items.subList(1, 2)) { false }
        BlueChat.addUser("new", 4, "t1", "src", own = false, origin = null)
        BlueChat.setQueued(items.subList(1, 2)) { false }
        messages = BlueChat.state.value.messages
        assertEquals(listOf("hi", "new", "second"), messages.map { it.text })
        // nothing waiting: the tail bubbles are gone
        BlueChat.setQueued(emptyList()) { false }
        assertEquals(listOf("hi", "new"), BlueChat.state.value.messages.map { it.text })
    }

    /**
     * A catch-up/gap-check page applied after newer live messages lands in
     * position by `at`, not at the tail — the dead-socket case where the
     * missed exchange must not appear after the user's next prompt.
     */
    @Test fun lateArrivingOlderMessagesInsertInOrder() {
        BlueChat.addUser("new prompt", 100, "t2", "src", own = true, origin = null)
        BlueChat.finishReply("t2", "new reply", at = 101, own = false, n = 0)
        BlueChat.addUser("old prompt", 50, "t1", "src", own = true, origin = null)
        BlueChat.finishReply("t1", "old reply", at = 51, own = false, n = 0)
        assertEquals(
            listOf("old prompt", "old reply", "new prompt", "new reply"),
            BlueChat.state.value.messages.map { it.text },
        )
    }

    /** Journal kinds → work-line letters; non-work frames get none. */
    @Test fun journalFramesMapToLetters() {
        fun letter(json: String) = BlueChat.frameLetter(JSONObject(json))
        assertEquals('T', letter("""{"kind":"thought"}"""))
        assertEquals('P', letter("""{"kind":"permission_request"}"""))
        // tool_call buckets: edits, web, reads, commands (incl. ACP kinds)
        assertEquals('E', letter("""{"kind":"tool_call","data":{"name":"edit"}}"""))
        assertEquals('E', letter("""{"kind":"tool_call","data":{"name":"Write"}}"""))
        assertEquals('W', letter("""{"kind":"tool_call","data":{"name":"web_search"}}"""))
        assertEquals('W', letter("""{"kind":"tool_call","data":{"name":"fetch"}}"""))
        assertEquals('R', letter("""{"kind":"tool_call","data":{"name":"read"}}"""))
        assertEquals('R', letter("""{"kind":"tool_call","data":{"name":"Grep"}}"""))
        assertEquals('T', letter("""{"kind":"tool_call","data":{"name":"think"}}"""))
        assertEquals('C', letter("""{"kind":"tool_call","data":{"name":"Bash"}}"""))
        assertEquals('C', letter("""{"kind":"tool_call","data":{"name":"mcp_call_tool"}}"""))
        assertEquals('C', letter("""{"kind":"tool_call","data":{}}"""))
        // The title stands in when the backend sent no name.
        assertEquals('E', letter("""{"kind":"tool_call","data":{"title":"edit"}}"""))
        // Not work frames — the reply and the turn's end move bubbles instead.
        assertNull(letter("""{"kind":"message"}"""))
        assertNull(letter("""{"kind":"user_message"}"""))
        assertNull(letter("""{"kind":"tool_result"}"""))
        assertNull(letter("""{"kind":"turn_result"}"""))
        assertNull(letter("""{"kind":"interrupted"}"""))
        assertNull(letter("""{"kind":"error"}"""))
    }

    /** Letters accumulate on the line; clearing resets the next segment. */
    @Test fun progressAccumulatesAndClears() {
        assertNull(BlueChat.state.value.progress)
        BlueChat.progressTick('T', 1)
        BlueChat.progressTick('C', 2)
        BlueChat.state.value.progress!!.let {
            assertEquals("TC", it.letters)
            assertEquals(1L, it.startedAt)
            assertEquals(2L, it.updatedAt)
        }
        BlueChat.clearProgress()
        assertNull(BlueChat.state.value.progress)
        // The next work segment starts a fresh line.
        BlueChat.progressTick('T', 5)
        assertEquals("T", BlueChat.state.value.progress!!.letters)
        assertEquals(5L, BlueChat.state.value.progress!!.startedAt)
    }

    /** The line is capped: a long turn keeps the latest letters. */
    @Test fun progressKeepsTheLatestLetters() {
        repeat(45) { BlueChat.progressTick('C', it.toLong()) }
        assertEquals(40, BlueChat.state.value.progress!!.letters.length)
        // A reset wipes the line with the rest of the chat.
        BlueChat.reset("test")
        assertNull(BlueChat.state.value.progress)
    }
}
