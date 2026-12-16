package com.bluesmart.recorder.ui.sms

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import com.bluesmart.recorder.sms.SmsDir
import com.bluesmart.recorder.sms.SmsEntry
import com.bluesmart.recorder.sms.SmsHub
import com.bluesmart.recorder.sms.SmsStatus
import com.bluesmart.recorder.ui.blue.copy
import com.bluesmart.recorder.ui.blue.timeFormat
import com.bluesmart.recorder.ui.components.ThreadOpenScroll
import com.bluesmart.recorder.ui.components.ArmOnStart
import com.bluesmart.recorder.ui.components.chatAtBottom
import kotlinx.coroutines.delay
import java.util.Date

/**
 * The persisted thread — bubbles right for outbound, left for inbound,
 * notices centered. Raw text: the `__hdr` line is part of the bubble.
 */
@Composable
internal fun SmsThread(
    messages: List<SmsEntry>,
    openScroll: ThreadOpenScroll,
    speakingMessageId: Long?,
    onSpeak: (Long) -> Unit,
    onResend: (Long) -> Unit,
) {
    val context = LocalContext.current
    val list = openScroll.list
    // The open jump: armed once per view open — first composition and every
    // stop→start of this surface — consumed here instantly, no animation.
    openScroll.ArmOnStart()
    LaunchedEffect(openScroll.armed, messages.size) {
        openScroll.consume(messages.size - 1)
    }

    LifecycleResumeEffect(Unit) {
        val hub = SmsHub.get(context)
        hub.viewing = true
        hub.markRead()
        onPauseOrDispose { hub.viewing = false }
    }

    val last = messages.lastOrNull()
    LaunchedEffect(messages.size, last?.text?.length) {
        if (messages.isEmpty()) return@LaunchedEffect
        if (chatAtBottom(list.layoutInfo.visibleItemsInfo.lastOrNull()?.index, messages.size)) {
            list.animateScrollToItem(messages.size - 1)
        }
    }

    if (messages.isEmpty()) {
        Box(contentAlignment = Alignment.Center, modifier = Modifier.fillMaxSize().padding(32.dp)) {
            Text(
                "Messages with the secretary appear here as SMS arrive",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                textAlign = TextAlign.Center,
            )
        }
    } else {
        LazyColumn(
            state = list,
            verticalArrangement = Arrangement.spacedBy(8.dp),
            contentPadding = PaddingValues(8.dp),
            modifier = Modifier.fillMaxSize(),
        ) {
            items(messages, key = { it.id }) { message ->
                SmsBubble(
                    message = message,
                    speaking = speakingMessageId == message.id,
                    onTap = { onSpeak(message.id) },
                    onLongPress = { copy(context, message.text) },
                    onResend = { onResend(message.id) },
                )
            }
        }
    }
}
@OptIn(ExperimentalFoundationApi::class)
@Composable
private fun SmsBubble(
    message: SmsEntry,
    speaking: Boolean,
    onTap: () -> Unit,
    onLongPress: () -> Unit,
    onResend: () -> Unit,
) {
    val scheme = MaterialTheme.colorScheme
    if (message.dir == SmsDir.NOTICE) {
        Text(
            message.text,
            style = MaterialTheme.typography.labelMedium,
            color = scheme.error,
            textAlign = TextAlign.Center,
            modifier = Modifier.fillMaxWidth(),
        )
        return
    }
    val user = message.dir == SmsDir.OUT
    val failed = message.status == SmsStatus.FAILED
    var resendArmed by remember(message.id) { mutableStateOf(false) }
    LaunchedEffect(resendArmed) {
        if (resendArmed) {
            delay(4_000)
            resendArmed = false
        }
    }
    Column(
        horizontalAlignment = if (user) Alignment.End else Alignment.Start,
        modifier = Modifier.fillMaxWidth(),
    ) {
        Surface(
            shape = RoundedCornerShape(
                topStart = 16.dp, topEnd = 16.dp,
                bottomStart = if (user) 16.dp else 4.dp,
                bottomEnd = if (user) 4.dp else 16.dp,
            ),
            color = when {
                speaking -> scheme.tertiaryContainer
                user -> scheme.primaryContainer
                else -> scheme.surfaceVariant
            },
            border = if (failed) {
                BorderStroke(1.dp, scheme.error.copy(alpha = 0.5f))
            } else {
                null
            },
            modifier = Modifier
                .widthIn(max = 320.dp)
                .clip(RoundedCornerShape(16.dp))
                .combinedClickable(
                    onClick = when {
                        failed -> {
                            { if (resendArmed) onResend() else resendArmed = true }
                        }
                        user -> ({})
                        else -> onTap
                    },
                    onLongClick = onLongPress,
                ),
        ) {
            Text(
                message.text.ifEmpty { "…" },
                style = MaterialTheme.typography.bodyMedium,
                modifier = Modifier.padding(horizontal = 12.dp, vertical = 8.dp),
            )
        }
        Text(
            smsMeta(message, resendArmed),
            style = MaterialTheme.typography.labelSmall,
            color = if (failed || resendArmed) scheme.error else scheme.onSurfaceVariant,
            modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
        )
    }
}

/** "14:02 · sent" / "14:02 · sms · tap again to resend" */
private fun smsMeta(message: SmsEntry, resendArmed: Boolean): String = buildList {
    add(timeFormat.format(Date(message.at)))
    when (message.status) {
        SmsStatus.PENDING -> add("sending…")
        SmsStatus.SENT -> add("sent")
        SmsStatus.FAILED -> add("send failed")
        SmsStatus.NONE -> if (message.dir == SmsDir.IN) add("sms")
    }
    if (resendArmed) add("tap again to resend")
}.joinToString(" · ")
