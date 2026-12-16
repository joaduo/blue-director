package com.bluesmart.recorder.sms

import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import org.json.JSONObject
import java.io.File

/** Direction of a thread entry — [NOTICE] is a local status line, never on the air. */
enum class SmsDir { IN, OUT, NOTICE }

/** Where an outbound entry stands: [NONE] for inbound/notice rows. */
enum class SmsStatus { NONE, PENDING, SENT, FAILED }

/**
 * One entry of the SMS thread. [text] is the raw wire body — the `__hdr`
 * line included, since the debug view shows messages complete.
 */
data class SmsEntry(
    val id: Long,
    val dir: SmsDir,
    val text: String,
    val at: Long,
    val status: SmsStatus = SmsStatus.NONE,
) {
    fun toJson(): JSONObject = JSONObject()
        .put("id", id)
        .put("dir", dir.name)
        .put("text", text)
        .put("at", at)
        .put("status", status.name)

    companion object {
        fun fromJson(json: JSONObject): SmsEntry? {
            val dir = SmsDir.entries.firstOrNull { it.name == json.optString("dir") } ?: return null
            return SmsEntry(
                id = json.optLong("id"),
                dir = dir,
                text = json.optString("text"),
                at = json.optLong("at"),
                status = SmsStatus.entries.firstOrNull { it.name == json.optString("status") }
                    ?: SmsStatus.NONE,
            )
        }
    }
}

/**
 * The persisted single SMS thread: one JSON object per line in [file]
 * (append-only; the file is rewritten only when it outgrows [MAX]).
 * SMS mode is entered when there is no internet, so the history must
 * survive process death — an empty thread is what the first-session
 * config header keys off.
 */
class SmsStore(private val file: File) {

    private val _entries = MutableStateFlow(load())
    val entries: StateFlow<List<SmsEntry>> = _entries.asStateFlow()

    private var nextId = (_entries.value.maxOfOrNull { it.id } ?: 0) + 1

    @Synchronized
    fun append(dir: SmsDir, text: String, at: Long, status: SmsStatus = SmsStatus.NONE): SmsEntry {
        val entry = SmsEntry(nextId++, dir, text, at, status)
        file.parentFile?.mkdirs()
        try {
            file.appendText(entry.toJson().toString() + "\n")
        } catch (_: Exception) {
            // A persisted store that can't write still shows the message.
        }
        _entries.value = _entries.value + entry
        trim()
        return entry
    }

    @Synchronized
    fun update(id: Long, change: (SmsEntry) -> SmsEntry) {
        val list = _entries.value.map { if (it.id == id) change(it) else it }
        if (list == _entries.value) return
        _entries.value = list
        rewrite()
    }

    @Synchronized
    fun clear() {
        _entries.value = emptyList()
        file.delete()
    }

    private fun trim() {
        if (_entries.value.size <= MAX + TRIM_SLACK) return
        _entries.value = _entries.value.takeLast(MAX)
        rewrite()
    }

    private fun rewrite() {
        try {
            file.writeText(_entries.value.joinToString("") { it.toJson().toString() + "\n" })
        } catch (_: Exception) {
        }
    }

    private fun load(): List<SmsEntry> = try {
        file.takeIf { it.exists() }?.readLines()
            ?.mapNotNull { line -> runCatching { SmsEntry.fromJson(JSONObject(line)) }.getOrNull() }
            ?.takeLast(MAX)
            .orEmpty()
    } catch (_: Exception) {
        emptyList()
    }

    companion object {
        const val FILE_NAME = "sms_thread.jsonl"
        const val MAX = 500
        private const val TRIM_SLACK = 50
    }
}
