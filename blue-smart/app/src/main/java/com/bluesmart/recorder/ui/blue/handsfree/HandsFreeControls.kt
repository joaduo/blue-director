package com.bluesmart.recorder.ui.blue.handsfree

import android.os.SystemClock
import androidx.compose.foundation.background
import androidx.compose.foundation.basicMarquee
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.automirrored.outlined.PlaylistAdd
import androidx.compose.material.icons.outlined.BackHand
import androidx.compose.material.icons.outlined.Close
import androidx.compose.material.icons.outlined.Keyboard
import androidx.compose.material.icons.outlined.Mic
import androidx.compose.material.icons.outlined.Refresh
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.outlined.VideogameAsset
import androidx.compose.material.icons.outlined.VolumeOff
import androidx.compose.material.icons.outlined.VolumeUp
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.focus.FocusRequester
import androidx.compose.ui.focus.focusRequester
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.blue.ThresholdScale
import com.bluesmart.recorder.service.MicLevel
import com.bluesmart.recorder.service.Phase
import com.bluesmart.recorder.service.RecorderState
import com.bluesmart.recorder.ui.blue.elapsedText
import com.bluesmart.recorder.ui.components.RecordButton
import com.bluesmart.recorder.ui.components.Tip
import com.bluesmart.recorder.ui.theme.LocalRecorderColors
import kotlinx.coroutines.delay

/**
 * The single bottom row: the quick-settings gear (while any section
 * is pinned into it) and the quick toggles the Audio screen's Bottom bar
 * section picked on the left; the record button on the far right; and
 * between them the status marquee plus a fixed slot — a cancel X while a
 * take is open, a queue icon while a turn runs, a record-resume mic
 * while it only speaks — so nothing ever shifts
 * the controls.
 */
@Composable
internal fun HandsFreeControls(
    recorder: RecorderState,
    busy: Boolean,
    handsFree: Boolean,
    mediaButtons: Boolean,
    musicMode: Boolean,
    muted: Boolean,
    bottomButtons: Set<BottomBarButton>,
    gearAvailable: Boolean,
    configOpen: Boolean,
    textOpen: Boolean,
    onText: () -> Unit,
    onGear: () -> Unit,
    onHandsFree: () -> Unit,
    onMuted: () -> Unit,
    onMediaButtons: () -> Unit,
    onCancel: () -> Unit,
    onRetry: () -> Unit,
    onRecord: () -> Unit,
    onQueue: () -> Unit,
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(start = 12.dp, end = 8.dp, top = 4.dp),
    ) {
        if (gearAvailable) {
            Tip("Quick settings - Show or hide the sections pinned from the settings screens") {
                FilledIconButton(
                    onClick = onGear,
                    colors = IconButtonDefaults.filledIconButtonColors(
                        containerColor = if (configOpen) {
                            MaterialTheme.colorScheme.primaryContainer
                        } else {
                            MaterialTheme.colorScheme.surfaceVariant
                        },
                        contentColor = if (configOpen) {
                            MaterialTheme.colorScheme.onPrimaryContainer
                        } else {
                            MaterialTheme.colorScheme.onSurfaceVariant
                        },
                    ),
                    modifier = Modifier.size(40.dp),
                ) {
                    Icon(
                        Icons.Outlined.Settings,
                        contentDescription = "Quick settings",
                        modifier = Modifier.size(20.dp),
                    )
                }
            }
        }
        if (BottomBarButton.MEDIA_BUTTONS in bottomButtons) {
            MediaButtonsToggle(on = mediaButtons, ceded = musicMode, onClick = onMediaButtons)
        }
        if (BottomBarButton.HANDS_FREE in bottomButtons) {
            HandsFreeToggle(
                on = handsFree,
                paused = recorder.blue && recorder.handsFreePaused,
                suspended = muted,
                onClick = onHandsFree,
            )
        }
        if (BottomBarButton.TEXT_ENTRY in bottomButtons) {
            TextPromptToggle(open = textOpen, onClick = onText)
        }
        if (BottomBarButton.MUTE in bottomButtons) {
            MuteToggle(on = muted, onClick = onMuted)
        }
        HandsFreeStatus(recorder, muted, modifier = Modifier.weight(1f).padding(horizontal = 8.dp))
        // A kept failed take offers its resend until one goes through.
        if (recorder.retryPending) {
            Tip("Resend take - Retry the take that failed to send") {
                IconButton(onClick = onRetry, modifier = Modifier.size(36.dp)) {
                    Icon(
                        Icons.Outlined.Refresh,
                        contentDescription = "Resend take",
                        tint = MaterialTheme.colorScheme.error,
                        modifier = Modifier.size(22.dp),
                    )
                }
            }
        }
        // Keeps its slot while idle so the record button never shifts.
        Box(contentAlignment = Alignment.Center, modifier = Modifier.size(40.dp)) {
            when {
                recorder.phase != Phase.IDLE -> Tip(
                    "Cancel take - Discard the recording; nothing is transcribed or sent"
                ) {
                    IconButton(onClick = onCancel) {
                        Icon(
                            Icons.Outlined.Close,
                            contentDescription = "Cancel take",
                            tint = MaterialTheme.colorScheme.error,
                        )
                    }
                }
                recorder.turnRunning -> Tip(
                    "Queue a take - Record now; the message sends when the current reply ends"
                ) {
                    IconButton(onClick = onQueue) {
                        Icon(
                            Icons.AutoMirrored.Outlined.PlaylistAdd,
                            contentDescription = "Queue a take",
                            tint = MaterialTheme.colorScheme.primary,
                        )
                    }
                }
                // Pure speech (a reply read, a replayed message): the take
                // pauses it and the reply resumes when the take ends.
                recorder.speaking -> Tip(
                    "Record - The reply pauses and resumes after the take"
                ) {
                    IconButton(onClick = onQueue) {
                        Icon(
                            Icons.Outlined.Mic,
                            contentDescription = "Record, reply resumes",
                            tint = MaterialTheme.colorScheme.primary,
                        )
                    }
                }
            }
        }
        HandsFreeRecordButton(recorder = recorder, interrupt = busy, onClick = onRecord)
    }
}

/**
 * The typed-prompt input: a single-line field (paste works natively) and a
 * send button. Send — the button or the keyboard's action — submits,
 * clears the field and keeps the focus for the next message.
 */
@Composable
internal fun TextPromptRow(onSend: (String) -> Unit) {
    var text by rememberSaveable { mutableStateOf("") }
    val focus = remember { FocusRequester() }
    LaunchedEffect(Unit) { focus.requestFocus() }
    val send = {
        if (text.isNotBlank()) {
            onSend(text)
            text = ""
            focus.requestFocus()
        }
    }
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(start = 12.dp, end = 8.dp, top = 4.dp),
    ) {
        OutlinedTextField(
            value = text,
            onValueChange = { text = it },
            placeholder = { Text("Type a prompt…") },
            singleLine = true,
            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Send),
            keyboardActions = KeyboardActions(onSend = { send() }),
            modifier = Modifier.weight(1f).focusRequester(focus),
        )
        Tip("Send prompt (Enter) - Submit the typed prompt to the conversation") {
            IconButton(onClick = send, enabled = text.isNotBlank()) {
                Icon(
                    Icons.AutoMirrored.Filled.Send,
                    contentDescription = "Send prompt",
                    tint = if (text.isNotBlank()) {
                        MaterialTheme.colorScheme.primary
                    } else {
                        MaterialTheme.colorScheme.onSurfaceVariant
                    },
                )
            }
        }
    }
}

/** Opens or closes the typed-prompt row: a keyboard, filled while the row is open. */
@Composable
private fun TextPromptToggle(open: Boolean, onClick: () -> Unit) {
    Tip("Text prompt - Type and send a written prompt") {
        if (!open) {
            IconButton(onClick = onClick) {
                Icon(
                    Icons.Outlined.Keyboard,
                    contentDescription = "Text prompt",
                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
        } else {
            FilledIconButton(
                onClick = onClick,
                colors = IconButtonDefaults.filledIconButtonColors(
                    containerColor = MaterialTheme.colorScheme.primaryContainer,
                    contentColor = MaterialTheme.colorScheme.onPrimaryContainer,
                ),
            ) {
                Icon(Icons.Outlined.Keyboard, contentDescription = "Text prompt")
            }
        }
    }
}

/** The record button in a fixed-size box — the upload ring can't widen the row. */
@Composable
private fun HandsFreeRecordButton(recorder: RecorderState, interrupt: Boolean, onClick: () -> Unit) {
    Tip(
        if (interrupt) {
            "Interrupt and record - Stop the reply and start a take right away"
        } else {
            "Record a take - Tap to start, tap again to send the audio"
        }
    ) {
        Box(contentAlignment = Alignment.Center, modifier = Modifier.size(56.dp)) {
            if (recorder.uploading) {
                CircularProgressIndicator(strokeWidth = 3.dp, modifier = Modifier.size(56.dp))
            }
            RecordButton(phase = recorder.phase, onClick = onClick, size = 48.dp)
        }
    }
}

/**
 * The status text inside the bottom row: it marquees within its slot
 * instead of moving the controls around it.
 */
@Composable
private fun HandsFreeStatus(recorder: RecorderState, muted: Boolean, modifier: Modifier = Modifier) {
    val colors = LocalRecorderColors.current
    var now by remember { mutableLongStateOf(SystemClock.elapsedRealtime()) }
    LaunchedEffect(recorder.phase, recorder.startedAtElapsed) {
        while (recorder.phase == Phase.RECORDING) {
            now = SystemClock.elapsedRealtime()
            delay(500)
        }
    }
    val status: Pair<String, Color>? = when {
        recorder.phase == Phase.RECORDING ->
            (elapsedText(recorder.startedAtElapsed, now) +
                (recorder.secondsLeft?.let { "  ·  $it s left" } ?: "")) to colors.recordingLabel
        recorder.phase == Phase.CONNECTING ->
            "Connecting headset mic…" to colors.connectingLabel
        recorder.blue && recorder.musicMode ->
            "music mode — replies stay silent" to MaterialTheme.colorScheme.tertiary
        recorder.blue && muted ->
            "muted — replies stay silent" to MaterialTheme.colorScheme.tertiary
        recorder.blue && recorder.retryPending ->
            "take failed to send — tap ↻ to resend" to MaterialTheme.colorScheme.error
        recorder.blue && recorder.handsFreePaused && !recorder.turnRunning ->
            "hands-free paused — tap to resume" to MaterialTheme.colorScheme.onSurfaceVariant
        recorder.blue && recorder.turnStatus != null ->
            recorder.turnStatus to MaterialTheme.colorScheme.onSurfaceVariant
        else -> null
    }
    Box(contentAlignment = Alignment.CenterStart, modifier = modifier) {
        status?.let { (text, color) ->
            Text(
                text,
                style = MaterialTheme.typography.bodyMedium,
                color = color,
                maxLines = 1,
                modifier = Modifier.basicMarquee(),
            )
        }
    }
}

/**
 * The take's live mic level as a hairline just above the silence window:
 * same scale and effective cut as the settings' LevelMeter, only the cut
 * marker sits on the voice side of the threshold instead of inside the
 * silence zone.
 */
@Composable
internal fun MicLevelBar(level: MicLevel?, threshold: Int) {
    val scheme = MaterialTheme.colorScheme
    fun pos(rms: Float) = ThresholdScale.posOf(rms * 1000)
    val mark = pos(level?.enterRms ?: threshold / 1000f).coerceIn(0.001f, 0.999f)
    val fill = level?.let { pos(it.rms) } ?: 0f

    Box(contentAlignment = Alignment.CenterStart, modifier = Modifier.fillMaxWidth().height(10.dp)) {
        Box(Modifier.fillMaxWidth().height(2.dp).background(scheme.surfaceVariant))
        if (fill > 0f) {
            Box(
                Modifier.fillMaxWidth(fill)
                    .height(2.dp)
                    .background(if (level?.voice == true) Color(0xFF43A047) else scheme.outline),
            )
        }
        // The tick occupies the first 2 dp past the cut — LevelMeter's
        // sits in the last 2 dp of the silence zone.
        Box(Modifier.align(Alignment.CenterEnd).fillMaxWidth(1f - mark).fillMaxHeight()) {
            Box(Modifier.align(Alignment.CenterStart).size(2.dp, 10.dp).background(scheme.primary))
        }
    }
}

/**
 * The take's silence window as a hairline at the very bottom of the screen:
 * it fills while quiet accumulates — toward the no-speech discard before
 * any voice, toward the auto-send after — like the settings' SilenceMeter.
 */
@Composable
internal fun SilenceWindowBar(level: MicLevel?) {
    val scheme = MaterialTheme.colorScheme
    val progress = level?.takeIf { !it.measuring && it.quietLimitMs > 0 }
        ?.let { (it.quietMs.toFloat() / it.quietLimitMs).coerceIn(0f, 1f) } ?: 0f
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .height(3.dp)
            .background(scheme.surfaceVariant),
    ) {
        if (progress > 0f) {
            Box(
                Modifier.fillMaxWidth(progress)
                    .fillMaxHeight()
                    .background(if (progress >= 0.8f) scheme.error else scheme.tertiary),
            )
        }
    }
}

/**
 * The loop's on/off as an icon: a raised hand — filled while it runs,
 * hollow when off. Under mute ([suspended]) the loop stays selected but
 * disabled: the fill stays (the user chose it) in a quieter tone and the
 * tap does nothing — unmute resumes it.
 */
@Composable
private fun HandsFreeToggle(on: Boolean, paused: Boolean, suspended: Boolean, onClick: () -> Unit) {
    Tip(
        when {
            !on -> "Hands-free conversation - Off; tap to reopen the mic after each reply"
            suspended -> "Hands-free conversation - Suspended while muted; unmute to resume it"
            paused -> "Hands-free conversation - Paused; any take resumes it"
            else -> "Hands-free conversation - On; the mic reopens after each reply is read"
        }
    ) {
        if (!on) {
            IconButton(onClick = onClick) {
                Icon(
                    Icons.Outlined.BackHand,
                    contentDescription = "Hands-free conversation",
                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
        } else {
            // The state reads in the fill, not only the tint: primary while
            // the loop runs, a tertiary tone while paused, secondary while
            // suspended under mute.
            FilledIconButton(
                onClick = onClick,
                enabled = !suspended,
                colors = IconButtonDefaults.filledIconButtonColors(
                    containerColor = if (paused) {
                        MaterialTheme.colorScheme.tertiaryContainer
                    } else {
                        MaterialTheme.colorScheme.primaryContainer
                    },
                    contentColor = if (paused) {
                        MaterialTheme.colorScheme.onTertiaryContainer
                    } else {
                        MaterialTheme.colorScheme.onPrimaryContainer
                    },
                    disabledContainerColor = MaterialTheme.colorScheme.secondaryContainer,
                    disabledContentColor = MaterialTheme.colorScheme.onSecondaryContainer,
                ),
            ) {
                Icon(Icons.Outlined.BackHand, contentDescription = "Hands-free conversation")
            }
        }
    }
}

/**
 * The global mute: the icon is the state — a plain speaker while the app
 * can be heard, a slashed one filled while every sound of the app is off.
 * Takes keep recording and sending.
 */
@Composable
private fun MuteToggle(on: Boolean, onClick: () -> Unit) {
    Tip("Mute - Silence every sound of the app; recording still works") {
        if (!on) {
            IconButton(onClick = onClick) {
                Icon(
                    Icons.Outlined.VolumeUp,
                    contentDescription = "Mute",
                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
        } else {
            FilledIconButton(
                onClick = onClick,
                colors = IconButtonDefaults.filledIconButtonColors(
                    containerColor = MaterialTheme.colorScheme.primaryContainer,
                    contentColor = MaterialTheme.colorScheme.onPrimaryContainer,
                ),
            ) {
                Icon(Icons.Outlined.VolumeOff, contentDescription = "Mute")
            }
        }
    }
}

/**
 * The media-keys interception toggle: a gamepad — filled while the
 * silent-loop session owns watch/headset/widget keys, hollow when they are
 * free for other apps. Off stays connected; only the lockscreen player and
 * the keys' ownership go away. Under music mode ([ceded]) they belong to
 * the player and a tap is the local way back to conversation.
 */
@Composable
private fun MediaButtonsToggle(on: Boolean, ceded: Boolean, onClick: () -> Unit) {
    Tip(
        when {
            ceded -> "Media keys - Ceded to the music player (music mode); tap to return to conversation"
            on -> "Media keys - Watch and headset keys start takes; tap to free them for other apps"
            else -> "Media keys - Off; other apps own watch and headset keys — tap to intercept them"
        }
    ) {
        if (!on) {
            IconButton(onClick = onClick) {
                Icon(
                    Icons.Outlined.VideogameAsset,
                    contentDescription = "Media keys",
                    tint = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
        } else {
            FilledIconButton(
                onClick = onClick,
                colors = IconButtonDefaults.filledIconButtonColors(
                    containerColor = MaterialTheme.colorScheme.primaryContainer,
                    contentColor = MaterialTheme.colorScheme.onPrimaryContainer,
                ),
            ) {
                Icon(Icons.Outlined.VideogameAsset, contentDescription = "Media keys")
            }
        }
    }
}
