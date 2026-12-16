package com.bluesmart.recorder.blue

/** Turns a markdown reply into text that sounds right when read aloud. */
object SpeechText {

    private val codeBlock = Regex("```[\\s\\S]*?(```|$)")
    private val inlineCode = Regex("`([^`]*)`")
    private val image = Regex("!\\[([^\\]]*)]\\([^)]*\\)")
    private val link = Regex("\\[([^\\]]+)]\\([^)]*\\)")
    private val url = Regex("(?i)\\b(?:https?://|www\\.)\\S+")
    private val heading = Regex("(?m)^\\s{0,3}#{1,6}\\s+")
    private val quote = Regex("(?m)^\\s{0,3}>\\s?")
    private val bullet = Regex("(?m)^\\s*[-*+]\\s+")
    private val rule = Regex("(?m)^\\s*([-*_])(\\s*\\1){2,}\\s*$")
    // Not inside words, so snake_case and 2*3*4 survive.
    private val emphasis = Regex("(?<![\\w*_~])(\\*\\*|__|\\*|_|~~)(\\S(?:[\\s\\S]*?\\S)?)\\1(?![\\w*_~])")
    private val tableSeparator = Regex("(?m)^\\s*\\|?\\s*:?-{2,}:?\\s*(\\|\\s*:?-{2,}:?\\s*)*\\|?\\s*$")
    private val pipes = Regex("\\s*\\|\\s*")
    private val blankLines = Regex("\\n{2,}")
    private val spaces = Regex("[ \\t]{2,}")

    fun clean(text: String): String {
        var t = text
        t = codeBlock.replace(t) { " code omitted. " }
        t = image.replace(t) { it.groupValues[1] }
        t = link.replace(t) { it.groupValues[1] }
        t = url.replace(t) { "link" }
        t = inlineCode.replace(t) { it.groupValues[1] }
        t = rule.replace(t, "")
        t = tableSeparator.replace(t, "")
        t = heading.replace(t, "")
        t = quote.replace(t, "")
        t = bullet.replace(t, "")
        // Twice, for nested marks like ***bold italic***.
        repeat(2) { t = emphasis.replace(t) { m -> m.groupValues[2] } }
        t = t.lines().joinToString("\n") { line ->
            if (line.count { it == '|' } >= 2) pipes.replace(line.trim().trim('|').trim(), ", ") else line
        }
        t = blankLines.replace(t, "\n")
        t = spaces.replace(t, " ")
        return t.trim()
    }

    /** First words of [text] for the watch title, at most [max] characters. */
    fun excerpt(text: String, max: Int = 40): String {
        val oneLine = clean(text).replace('\n', ' ')
        if (oneLine.length <= max) return oneLine
        val cut = oneLine.take(max)
        val space = cut.lastIndexOf(' ')
        return (if (space > max / 2) cut.take(space) else cut).trimEnd(',', '.', ';', ':') + "…"
    }
}
