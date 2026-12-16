package com.bluesmart.recorder.ui.blue

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.ExperimentalFoundationApi
import androidx.compose.foundation.combinedClickable
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.blue.AgentProgress
import com.bluesmart.recorder.blue.BlueChat
import com.bluesmart.recorder.blue.ChatMark
import com.bluesmart.recorder.blue.ChatMessage
import com.bluesmart.recorder.blue.ChatRole
import com.bluesmart.recorder.blue.SecretaryApi
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import java.util.Date

@OptIn(ExperimentalFoundationApi::class)
@Composable
internal fun MessageRow(
    message: ChatMessage,
    speaking: Boolean,
    onTap: () -> Unit,
    onLongPress: () -> Unit,
    onDrop: () -> Unit = {},
) {
    val scheme = MaterialTheme.colorScheme
    if (message.role == ChatRole.MERGE) {
        MergeOfferBubble(message)
        return
    }
    if (message.role == ChatRole.NOTICE) {
        Text(
            message.text,
            style = MaterialTheme.typography.labelMedium,
            color = scheme.error,
            textAlign = TextAlign.Center,
            modifier = Modifier.fillMaxWidth(),
        )
        return
    }
    val user = message.role == ChatRole.USER
    val time = remember(message.at) { timeFormat.format(Date(message.at)) }
    // A queued prompt's cancel is the armed two-tap the header's delete
    // uses: the first tap warns, the second drops it (it never runs).
    var dropArmed by remember(message.id) { mutableStateOf(false) }
    LaunchedEffect(dropArmed) {
        if (dropArmed) {
            delay(4_000)
            dropArmed = false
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
                user && message.own -> scheme.primaryContainer
                user -> scheme.secondaryContainer
                else -> scheme.surfaceVariant
            },
            border = if (message.queued) {
                BorderStroke(1.dp, scheme.primary.copy(alpha = 0.5f))
            } else {
                null
            },
            modifier = Modifier
                .widthIn(max = 320.dp)
                .alpha(if (message.quiet || message.queued) 0.7f else 1f)
                .clip(RoundedCornerShape(16.dp))
                .combinedClickable(
                    onClick = when {
                        message.queued -> {
                            { if (dropArmed) onDrop() else dropArmed = true }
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
            metaLine(message, time, dropArmed),
            style = MaterialTheme.typography.labelSmall,
            color = if (ChatMark.ERROR in message.marks || dropArmed) scheme.error else scheme.onSurfaceVariant,
            modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
        )
    }
}

/**
 * The agent's work line — a transient centered bubble under the latest
 * message while the agent processes: one letter per live journal event
 * (T thought · C command · E edit · W web · R read · P waiting on a
 * permission) plus the elapsed time of the segment. It is state, not a
 * message: the next reply bubble or the turn's end removes it.
 */
@Composable
internal fun ProgressRow(progress: AgentProgress) {
    val scheme = MaterialTheme.colorScheme
    var now by remember { mutableLongStateOf(System.currentTimeMillis()) }
    LaunchedEffect(Unit) {
        while (true) {
            now = System.currentTimeMillis()
            delay(1_000)
        }
    }
    Column(
        horizontalAlignment = Alignment.CenterHorizontally,
        modifier = Modifier.fillMaxWidth().semantics { contentDescription = "agent working" },
    ) {
        Surface(
            shape = RoundedCornerShape(12.dp),
            color = scheme.surfaceVariant,
            modifier = Modifier.alpha(0.85f),
        ) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                modifier = Modifier.padding(horizontal = 10.dp, vertical = 5.dp),
            ) {
                CircularProgressIndicator(
                    strokeWidth = 2.dp,
                    color = scheme.onSurfaceVariant,
                    modifier = Modifier.size(12.dp),
                )
                Spacer(Modifier.size(8.dp))
                Text(
                    progress.letters.toList().joinToString(" ") +
                        " · " + elapsedText(progress.startedAt, now),
                    style = MaterialTheme.typography.labelMedium,
                    color = scheme.onSurfaceVariant,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )
            }
        }
    }
}

/**
 * One stored `merge_offer` record — the inline merge-to-main bubble a
 * successful agent finish leaves in the secretary chat (the web client's
 * MergeOfferBubble twin). The record only says an offer happened — the
 * live status (`GET …/merge-status`, pending/merged/gone/error/expired)
 * resolves once the bubble shows and lands back on the message. Merge
 * runs the session merge endpoint (its refusal becomes the retryable
 * error state); two-step confirm like the web card.
 */
@Composable
internal fun MergeOfferBubble(message: ChatMessage) {
    val offer = message.mergeOffer ?: return
    val context = LocalContext.current
    val scope = rememberCoroutineScope()
    val api = remember(context) { SecretaryApi(context) }
    val scheme = MaterialTheme.colorScheme

    suspend fun resolveStatus() {
        try {
            val res = api.mergeStatus(offer.blueId, offer.offerId)
            BlueChat.updateMergeOffer(message.id) {
                it.copy(
                    status = res.optString("status").ifEmpty { it.status },
                    detail = res.optString("detail").ifEmpty { null },
                )
            }
        } catch (e: Exception) {
            // A failed check leaves the offer pending — Merge still reaches
            // the real gate (the POST refuses with the reason).
            BlueChat.updateMergeOffer(message.id) {
                it.copy(detail = e.message ?: "status check failed")
            }
        }
    }

    LaunchedEffect(message.id) { resolveStatus() }

    val label = offer.checkoutName ?: offer.checkout ?: "the session checkout"
    val terminal = offer.status in setOf("merged", "gone", "expired", "unknown")
    var armed by remember(message.id) { mutableStateOf(false) }
    var merging by remember(message.id) { mutableStateOf(false) }
    LaunchedEffect(armed) {
        if (armed) {
            delay(4_000)
            armed = false
        }
    }
    Surface(
        shape = RoundedCornerShape(12.dp),
        color = when (offer.status) {
            "merged" -> scheme.tertiaryContainer
            "error" -> scheme.errorContainer
            else -> scheme.surfaceVariant
        },
        modifier = Modifier.fillMaxWidth(),
    ) {
        Row(
            verticalAlignment = Alignment.CenterVertically,
            modifier = Modifier.padding(horizontal = 10.dp, vertical = 4.dp),
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    when (offer.status) {
                        "merged" -> "$label merged to main"
                        "gone", "expired", "unknown" ->
                            "Agent ${offer.blueId} finished — merge no longer available"
                        else -> "Agent ${offer.blueId} finished — merge $label to main?"
                    },
                    style = MaterialTheme.typography.bodyMedium,
                    color = scheme.onSurface,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                )
                offer.detail?.let {
                    Text(
                        it,
                        style = MaterialTheme.typography.labelSmall,
                        color = if (offer.status == "error") scheme.error else scheme.onSurfaceVariant,
                        maxLines = 2,
                        overflow = TextOverflow.Ellipsis,
                    )
                }
            }
            when {
                offer.status == "error" -> TextButton(onClick = { scope.launch { resolveStatus() } }) {
                    Text("Retry")
                }
                !terminal -> TextButton(
                    enabled = !merging,
                    onClick = {
                        if (!armed) {
                            armed = true
                        } else {
                            armed = false
                            scope.launch {
                                merging = true
                                try {
                                    api.mergeSession(offer.blueId)
                                    BlueChat.updateMergeOffer(message.id) {
                                        it.copy(status = "merged", detail = null)
                                    }
                                } catch (e: Exception) {
                                    BlueChat.updateMergeOffer(message.id) {
                                        it.copy(status = "error", detail = e.message)
                                    }
                                } finally {
                                    merging = false
                                }
                            }
                        }
                    },
                ) {
                    if (merging) {
                        CircularProgressIndicator(
                            strokeWidth = 2.dp,
                            modifier = Modifier.size(12.dp),
                        )
                        Spacer(Modifier.size(6.dp))
                    }
                    Text(if (armed) "Confirm" else "Merge to main")
                }
            }
        }
    }
}
