package com.bluesmart.recorder.ui.sms

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * The take's footprint in the composer draft: insertion at the cursor,
 * partial rewrites, the final collapse, cancel lifting the span back
 * out, and user edits around (or into) the span while it is live.
 * The no-composer bypass is `TakeSpan.open(trackDraft = false)` — the
 * take owns no span and the draft is never touched.
 */
class TakeSpanTest {

    @Test
    fun `take writes at the cursor between words`() {
        val span = TakeSpan.open("hello world", 6, trackDraft = true)!!
        val (text, cursor) = span.write("hello world", "how are you")
        assertEquals("hello how are you world", text)
        assertEquals(text.indexOf("world"), cursor)
    }

    @Test
    fun `separators glue neither side`() {
        // Cursor right after "hello" (non-space before, space after).
        val span = TakeSpan.open("hello world", 5, trackDraft = true)!!
        val (text, _) = span.write("hello world", "how are you")
        assertEquals("hello how are you world", text)
    }

    @Test
    fun `insertion mid-word gets spaced on both sides`() {
        val span = TakeSpan.open("helloworld", 5, trackDraft = true)!!
        val (text, _) = span.write("helloworld", "and")
        assertEquals("hello and world", text)
    }

    @Test
    fun `insertion into an empty draft adds no separators`() {
        val span = TakeSpan.open("", 0, trackDraft = true)!!
        val (text, cursor) = span.write("", "hello")
        assertEquals("hello", text)
        assertEquals(5, cursor)
    }

    @Test
    fun `each partial replaces the span`() {
        val span = TakeSpan.open("", 0, trackDraft = true)!!
        val (t1, _) = span.write("", "hel")
        assertEquals("hel", t1)
        val (t2, cursor) = span.write(t1, "hello world")
        assertEquals("hello world", t2)
        assertEquals(11, cursor)
    }

    @Test
    fun `final text replaces the last partial`() {
        val span = TakeSpan.open("say ", 4, trackDraft = true)!!
        val (t1, _) = span.write("say ", "hello w")
        val (t2, cursor) = span.write(t1, "hello world")
        assertEquals("say hello world", t2)
        assertEquals(15, cursor)
    }

    @Test
    fun `cancel lifts the span and restores the draft`() {
        val span = TakeSpan.open("hello world", 5, trackDraft = true)!!
        val (partial, _) = span.write("hello world", "how are")
        assertEquals("hello how are world", partial)
        val (restored, cursor) = span.remove(partial)
        assertEquals("hello world", restored)
        assertEquals(5, cursor)
    }

    @Test
    fun `edits before the span shift it`() {
        val span = TakeSpan.open("foo bar", 4, trackDraft = true)!!
        val (t1, _) = span.write("foo bar", "take")
        assertEquals("foo take bar", t1)
        // User turns "foo" into "fooo" — the span moves one right.
        val edited = t1.replaceFirst("foo", "fooo")
        assertFalse(span.onUserEdit(t1, edited))
        val (t2, _) = span.write(edited, "take two")
        assertEquals("fooo take two bar", t2)
    }

    @Test
    fun `edits after the span leave it`() {
        val span = TakeSpan.open("hello", 5, trackDraft = true)!!
        val (t1, _) = span.write("hello", "hi")
        assertEquals("hello hi", t1)
        assertFalse(span.onUserEdit(t1, "$t1!"))
        val (t2, cursor) = span.write("$t1!", "hi there")
        assertEquals("hello hi there!", t2)
        assertEquals(14, cursor)
    }

    @Test
    fun `typing into the span freezes the take`() {
        val span = TakeSpan.open("hello", 5, trackDraft = true)!!
        val (t1, _) = span.write("hello", "hi")
        // The user replaces a char inside the span.
        val edited = t1.replaceRange(6, 7, "a")
        assertTrue(span.onUserEdit(t1, edited))
        assertTrue(span.frozen)
        // The take never writes again — the user's text is theirs.
        val (t2, _) = span.write(edited, "hi there")
        assertEquals(edited, t2)
    }

    @Test
    fun `deleting across the span freezes the take`() {
        val span = TakeSpan.open("hello", 5, trackDraft = true)!!
        val (t1, _) = span.write("hello", "hi")
        // User selects "o hi" and deletes it.
        assertTrue(span.onUserEdit(t1, "hell"))
        assertTrue(span.frozen)
    }

    @Test
    fun `selection-only moves do not freeze`() {
        val span = TakeSpan.open("hello", 5, trackDraft = true)!!
        val (t1, _) = span.write("hello", "hi")
        assertFalse(span.onUserEdit(t1, t1))
        assertFalse(span.frozen)
    }

    @Test
    fun `blank bodies write nothing`() {
        val span = TakeSpan.open("hello world", 6, trackDraft = true)!!
        val (text, cursor) = span.write("hello world", "")
        assertEquals("hello world", text)
        assertEquals(6, cursor)
    }

    @Test
    fun `hidden composer opens no span`() {
        assertNull(TakeSpan.open("draft", 0, trackDraft = false))
    }
}
