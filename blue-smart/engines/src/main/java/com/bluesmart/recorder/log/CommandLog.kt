package com.bluesmart.recorder.log

import android.content.Context
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Persistent log of take starts, stops and ignored commands, with who sent
 * them. Unlike [EventLog] it survives the process, so an unexpected take
 * (e.g. started by the car) can be traced afterwards. Keeps the last
 * [MAX_LINES] lines.
 */
object CommandLog {

    private const val FILE_NAME = "command_log.txt"
    private const val MAX_LINES = 500
    /** Trim only every so often, not on each append. */
    private const val TRIM_EVERY = 50

    private val timeFormat = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)
    private var appendsSinceTrim = 0

    private fun file(context: Context) = File(context.applicationContext.filesDir, FILE_NAME)

    /** Appends [message] here and to the [EventLog]. */
    @Synchronized
    fun add(context: Context, message: String) {
        EventLog.add(tag = EventLog.AUDIO, message = message)
        val line = "${timeFormat.format(Date())}  $message\n"
        try {
            val f = file(context)
            f.appendText(line)
            if (++appendsSinceTrim >= TRIM_EVERY) {
                appendsSinceTrim = 0
                val lines = f.readLines()
                if (lines.size > MAX_LINES) f.writeText(lines.takeLast(MAX_LINES).joinToString("\n", postfix = "\n"))
            }
        } catch (e: Exception) {
            EventLog.error(tag = EventLog.AUDIO, message = "command log: could not write (${e.message})")
        }
    }

    /** Stored lines, newest first. */
    @Synchronized
    fun read(context: Context): List<String> = try {
        file(context).takeIf { it.exists() }?.readLines()?.takeLast(MAX_LINES)?.reversed().orEmpty()
    } catch (e: Exception) {
        emptyList()
    }

    @Synchronized
    fun clear(context: Context) {
        file(context).delete()
    }
}
