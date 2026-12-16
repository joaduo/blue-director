package com.bluesmart.recorder.ui.blue.handsfree

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.lifecycle.compose.LifecycleResumeEffect
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.ChatState
import com.bluesmart.recorder.service.RecorderState
import com.bluesmart.recorder.ui.blue.MessageRow
import com.bluesmart.recorder.ui.blue.ProgressRow
import com.bluesmart.recorder.ui.blue.copy
import com.bluesmart.recorder.ui.blue.toggleSpeech
import com.bluesmart.recorder.ui.blue.unqueuePrompt
import com.bluesmart.recorder.ui.components.ThreadOpenScroll
import com.bluesmart.recorder.ui.components.ArmOnStart
import com.bluesmart.recorder.ui.components.chatAtBottom

/**
 * The message list inline — the chat view's content without its own header
 * or floating record button: this view supplies both. Same interactions:
 * tap a reply to hear it, long-press to copy.
 */
@Composable
internal fun HandsFreeChat(chat: ChatState, recorder: RecorderState, openScroll: ThreadOpenScroll) {
    val context = LocalContext.current
    val list = openScroll.list
    val progress = chat.progress
    val itemCount = chat.messages.size + if (progress != null) 1 else 0
    // The open jump: armed once per view open — first composition, every
    // stop→start of this surface, a conversation switch — consumed here
    // instantly, no animation.
    openScroll.ArmOnStart()
    LaunchedEffect(openScroll.armed, itemCount) {
        openScroll.consume(itemCount - 1)
    }
    LaunchedEffect(chat.conversationRef) { openScroll.arm() }

    LifecycleResumeEffect(Unit) {
        BlueChat.viewing = true
        BlueChat.markRead()
        BlueChat.onViewed?.invoke()
        onPauseOrDispose { BlueChat.viewing = false }
    }

    // Follow new messages (and the agent's work line under them) unless
    // the user scrolled up to read older ones.
    val last = chat.messages.lastOrNull()
    LaunchedEffect(chat.messages.size, last?.text?.length, progress != null, progress?.letters) {
        if (itemCount == 0) return@LaunchedEffect
        if (chatAtBottom(list.layoutInfo.visibleItemsInfo.lastOrNull()?.index, itemCount)) {
            list.animateScrollToItem(itemCount - 1)
        }
    }

    if (chat.messages.isEmpty() && progress == null) {
        Box(contentAlignment = Alignment.Center, modifier = Modifier.fillMaxSize().padding(32.dp)) {
            Text(
                if (recorder.blue) "Messages appear here as they arrive" else "Start blue mode to receive messages",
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
            items(chat.messages, key = { it.id }) { message ->
                MessageRow(
                    message = message,
                    speaking = recorder.speakingMessageId == message.id,
                    onTap = { toggleSpeech(context, message) },
                    onLongPress = { copy(context, message.text) },
                    onDrop = { unqueuePrompt(context, message) },
                )
            }
            // The agent's work line rides under the latest bubble — a
            // state item, not a message, so it never counts as unread.
            progress?.let { item(key = "agent-progress") { ProgressRow(it) } }
        }
    }
}
