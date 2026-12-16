package com.bluesmart.recorder.ui.blue

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import com.bluesmart.recorder.blue.ChatMark
import com.bluesmart.recorder.blue.ChatMessage
import com.bluesmart.recorder.blue.ChatRole
import com.bluesmart.recorder.blue.TakeOrigin
import com.bluesmart.recorder.service.RecordingMediaService
import com.bluesmart.recorder.service.ServiceStatus
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/** Bubble timestamps — shared with the SMS thread's meta lines. */
internal val timeFormat get() = SimpleDateFormat("HH:mm", Locale.getDefault())

/** "14:02 · blue-smart · watch · spoken" */
internal fun metaLine(message: ChatMessage, time: String, dropArmed: Boolean = false): String = buildList {
    add(time)
    if (message.role == ChatRole.USER) message.source?.let(::add)
    message.origin?.let { add(originLabel(it)) }
    if (message.queued) add(if (message.queuePosition > 0) "queued #${message.queuePosition}" else "queued")
    if (!message.final) add("typing…")
    if (message.quiet) add("quiet")
    message.marks.forEach { add(it.label) }
    if (dropArmed) add("tap again to drop")
}.joinToString(" · ")

/** Short name for who started a take. */
private fun originLabel(origin: String): String = when {
    origin.startsWith("com.garmin.") -> "watch"
    origin == "app" -> "app"
    origin == "notification" -> "notification"
    origin == "com.android.systemui" -> "widget"
    origin == "com.google.android.projection.gearhead" -> "Android Auto"
    origin == TakeOrigin.LIMIT -> "limit"
    else -> origin.substringAfterLast('.')
}

/** The service decides: read the message, or stop if it's the one being read. */
internal fun toggleSpeech(context: Context, message: ChatMessage) {
    if (!ServiceStatus.current.blue || message.text.isBlank()) return
    context.startService(
        Intent(context, RecordingMediaService::class.java)
            .setAction(RecordingMediaService.ACTION_SPEAK_MESSAGE)
            .putExtra(RecordingMediaService.EXTRA_MESSAGE_ID, message.id)
    )
}

/** Drop a queued prompt — the bubble's armed second tap; the server answers `turn_unqueued`. */
internal fun unqueuePrompt(context: Context, message: ChatMessage) {
    if (!ServiceStatus.current.blue || !message.queued || message.turnId == null) return
    context.startService(
        Intent(context, RecordingMediaService::class.java)
            .setAction(RecordingMediaService.ACTION_UNQUEUE_PROMPT)
            .putExtra(RecordingMediaService.EXTRA_TURN_ID, message.turnId)
    )
}

internal fun copy(context: Context, text: String) {
    context.getSystemService(ClipboardManager::class.java)
        ?.setPrimaryClip(ClipData.newPlainText("message", text))
}

internal fun elapsedText(startedAt: Long, now: Long): String {
    val seconds = if (startedAt == 0L) 0 else ((now - startedAt) / 1000).coerceAtLeast(0)
    return "%02d:%02d".format(seconds / 60, seconds % 60)
}
