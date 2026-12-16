package com.bluesmart.recorder.log

import android.util.Log
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** In-memory event log shared between the service and the UI (single process). */
object EventLog {

    enum class Level { DEBUG, INFO, ERROR }

    /**
     * One timestamped log line with its level. [tag] groups related lines
     * (e.g. [AUDIO]) so a view can filter them; null = general.
     */
    data class Entry(val level: Level, val line: String, val tag: String? = null)

    private const val MAX_ENTRIES = 300
    /** Logcat tag: `adb logcat -s BlueSmart` mirrors the on-screen log. */
    const val TAG = "BlueSmart"
    /** Entry tag of audio events: takes, the mic, the call link, music, earcons, the command log. */
    const val AUDIO = "audio"

    private val timeFormat = SimpleDateFormat("HH:mm:ss.SSS", Locale.US)
    private val _entries = MutableStateFlow<List<Entry>>(emptyList())

    /** Log lines, newest first. */
    val entries: StateFlow<List<Entry>> = _entries.asStateFlow()

    fun add(message: String, tag: String? = null) = log(Level.INFO, message, tag)

    /** Verbose detail meant for the Log screen's debug filter. */
    fun debug(message: String, tag: String? = null) = log(Level.DEBUG, message, tag)

    fun error(message: String, tag: String? = null) = log(Level.ERROR, message, tag)

    private fun log(level: Level, message: String, tag: String?) {
        when (level) {
            Level.DEBUG -> Log.d(TAG, message)
            Level.INFO -> Log.i(TAG, message)
            Level.ERROR -> Log.e(TAG, message)
        }
        // SimpleDateFormat is not thread-safe.
        val line = synchronized(timeFormat) { "${timeFormat.format(Date())}  $message" }
        _entries.update { (listOf(Entry(level, line, tag)) + it).take(MAX_ENTRIES) }
    }

    /** Clears the on-screen log (logcat keeps its own copy). */
    fun clear() {
        _entries.value = emptyList()
    }
}
