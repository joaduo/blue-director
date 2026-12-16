package com.bluesmart.recorder.sms

/**
 * The `__hdr` control header — the same grammar the SMS client applies
 * (blue-sms/README.md "Control header"): an optional first line
 * `__hdr k=v k=v` of space-separated `key=value` fields, no JSON, legible
 * in the phone's raw SMS view. The wire display keeps it verbatim; only
 * the spoken copy and the agent's prompt drop it.
 */
object SmsHeader {

    const val PREFIX = "__hdr"

    /**
     * Splits [text] into `(header fields, body)` — `({}, text)` when
     * there is no header; a header-only message returns an empty body.
     */
    fun parse(text: String): Pair<Map<String, String>, String> {
        if (!text.startsWith(PREFIX)) return emptyMap<String, String>() to text
        val rest = text.substring(PREFIX.length)
        if (rest.isNotEmpty() && !rest.startsWith(" ") && !rest.startsWith("\n") && !rest.startsWith("\r")) {
            return emptyMap<String, String>() to text
        }
        val lineEnd = text.indexOf('\n')
        val (line, body) = if (lineEnd < 0) text to "" else text.substring(0, lineEnd) to text.substring(lineEnd + 1)
        val fields = LinkedHashMap<String, String>()
        for (tok in line.substring(PREFIX.length).split(' ')) {
            val eq = tok.indexOf('=')
            if (eq > 0) fields[tok.substring(0, eq)] = tok.substring(eq + 1)
        }
        return fields to body
    }

    /** The `__hdr` line for [fields] (insertion order kept), or "" when empty. */
    fun format(fields: Map<String, String>): String =
        if (fields.isEmpty()) "" else PREFIX + fields.entries.joinToString("") { " ${it.key}=${it.value}" }

    /** The message without its header — what TTS reads. */
    fun payload(text: String): String = parse(text).second.trim()

    /**
     * True when [text] carries the quiet directive — a payload opening
     * with `__QUIET__` is painted, never spoken (mirrors
     * `bluedirector/directives.py` QUIET).
     */
    fun isQuiet(text: String): Boolean = payload(text).startsWith(QUIET)

    private const val QUIET = "__QUIET__"
}
