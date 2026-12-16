package com.bluesmart.recorder.blue

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class SpeechTextTest {

    @Test fun removesMarkdownMarks() {
        assertEquals("Title\nSome bold and italic text.", SpeechText.clean("# Title\n\nSome **bold** and _italic_ text."))
    }

    @Test fun codeBlocksAreOmitted() {
        val out = SpeechText.clean("Run this:\n```bash\nrm -rf build\n```\nthen retry.")
        assertTrue(out, out.contains("code omitted"))
        assertTrue(out, !out.contains("rm -rf"))
    }

    @Test fun inlineCodeKeepsItsText() {
        assertEquals("Call main now", SpeechText.clean("Call `main` now"))
    }

    @Test fun urlsAndLinks() {
        assertEquals("See link for details", SpeechText.clean("See https://example.com/a?b=c for details"))
        assertEquals("Read the docs today", SpeechText.clean("Read [the docs](https://x.y/z) today"))
    }

    @Test fun listsAndQuotes() {
        assertEquals("one\ntwo\nquoted", SpeechText.clean("- one\n* two\n> quoted"))
    }

    @Test fun tables() {
        val out = SpeechText.clean("| a | b |\n|---|---|\n| 1 | 2 |")
        assertEquals("a, b\n1, 2", out)
    }

    @Test fun snakeCaseIsNotEmphasis() {
        assertEquals("the file_name_here stays", SpeechText.clean("the file_name_here stays"))
    }

    @Test fun excerptCutsAtAWord() {
        val out = SpeechText.excerpt("The meeting with the design team moved to Thursday at nine.", 30)
        assertTrue(out, out.endsWith("…") && out.length <= 31)
        assertEquals("Short reply", SpeechText.excerpt("**Short** reply"))
    }
}
