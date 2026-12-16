package com.bluesmart.recorder.ui.sms

import androidx.compose.animation.core.LinearEasing
import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.basicMarquee
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.outlined.BackHand
import androidx.compose.material.icons.outlined.Close
import androidx.compose.material.icons.outlined.Keyboard
import androidx.compose.material.icons.outlined.Mic
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.outlined.Stop
import androidx.compose.material.icons.outlined.VideogameAsset
import androidx.compose.material.icons.outlined.VolumeOff
import androidx.compose.material.icons.outlined.VolumeUp
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.input.TextFieldValue
import androidx.compose.ui.unit.dp
import com.bluesmart.recorder.blue.BottomBarButton
import com.bluesmart.recorder.stt.RunPhase
import com.bluesmart.recorder.ui.components.Tip
import com.bluesmart.recorder.ui.theme.LocalRecorderColors

/** The composer field's growth cap, as a fraction of the screen height. */
private const val COMPOSER_MAX_HEIGHT_FRACTION = 0.4f
/**
 * The typed message row — shown while the "Text prompt" toggle is on.
 * The field is selection-aware so a voice take transcribes live at the
 * cursor; it grows with the draft up to ~40% of the screen height, then
 * scrolls internally. Pressed mid-take, the send button reads dictate &
 * send: the take finishes and the whole resulting draft ships.
 */
@Composable
internal fun SmsComposerRow(
    draft: TextFieldValue,
    enabled: Boolean,
    listening: Boolean,
    sendPending: Boolean,
    onDraft: (TextFieldValue) -> Unit,
    onSend: () -> Unit,
) {
    val maxHeight = LocalConfiguration.current.screenHeightDp.dp * COMPOSER_MAX_HEIGHT_FRACTION
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(start = 12.dp, end = 8.dp, top = 4.dp),
    ) {
        OutlinedTextField(
            value = draft,
            onValueChange = onDraft,
            placeholder = {
                Text(if (enabled) "Message the secretary…" else "Set the server number first")
            },
            enabled = enabled,
            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Send),
            keyboardActions = KeyboardActions(onSend = { if (draft.text.isNotBlank()) onSend() }),
            modifier = Modifier.weight(1f).heightIn(max = maxHeight),
        )
        Tip(
            when {
                sendPending -> "Send dictated text - The take is finishing; the resulting draft ships"
                listening -> "Send dictated text - Finish the take now and send the resulting draft"
                else -> "Send SMS (Enter) - Text the message to the server phone"
            }
        ) {
            IconButton(
                onClick = onSend,
                enabled = enabled && (listening || draft.text.isNotBlank()),
            ) {
                Icon(
                    Icons.AutoMirrored.Filled.Send,
                    contentDescription = if (sendPending || listening) "Send dictated text" else "Send SMS",
                    tint = when {
                        sendPending -> MaterialTheme.colorScheme.tertiary
                        enabled && (listening || draft.text.isNotBlank()) -> MaterialTheme.colorScheme.primary
                        else -> MaterialTheme.colorScheme.onSurfaceVariant
                    },
                )
            }
        }
    }
}

/**
 * The bottom row: the configured quick toggles — settings gear (while
 * any SMS section is pinned), hands-free, text prompt, media keys and
 * mute — then the server-status marquee and the take buttons (a mic
 * that starts, an X that cancels). Toggles left out of the bar config
 * simply don't render; the take buttons always stay.
 */
@Composable
internal fun SmsControls(
    state: SmsUiState,
    gearAvailable: Boolean,
    configOpen: Boolean,
    onGear: () -> Unit,
    onHandsFree: () -> Unit,
    onTextPrompt: () -> Unit,
    onMediaButtons: () -> Unit,
    onMuted: () -> Unit,
    onRecord: () -> Unit,
    onCancelTake: () -> Unit,
) {
    Row(
        verticalAlignment = Alignment.CenterVertically,
        modifier = Modifier.fillMaxWidth().padding(start = 12.dp, end = 8.dp, top = 4.dp, bottom = 4.dp),
    ) {
        if (gearAvailable) {
            Tip("Quick settings - Show or hide the sections pinned from the SMS settings") {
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
        if (BottomBarButton.HANDS_FREE in state.bottomButtons) {
            Tip(
                when {
                    !state.handsFree -> "Hands-free - Off; tap to reopen the mic after each reply"
                    state.muted -> "Hands-free - Suspended while muted; unmute to resume it"
                    state.musicMode -> "Hands-free - Suspended in music mode"
                    else -> "Hands-free - On; the mic reopens after each reply is read"
                }
            ) {
                if (!state.handsFree) {
                    IconButton(onClick = onHandsFree) {
                        Icon(
                            Icons.Outlined.BackHand,
                            contentDescription = "Hands-free",
                            tint = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                } else {
                    FilledIconButton(
                        onClick = onHandsFree,
                        enabled = !state.muted && !state.musicMode,
                        colors = IconButtonDefaults.filledIconButtonColors(
                            containerColor = MaterialTheme.colorScheme.primaryContainer,
                            contentColor = MaterialTheme.colorScheme.onPrimaryContainer,
                            disabledContainerColor = MaterialTheme.colorScheme.secondaryContainer,
                            disabledContentColor = MaterialTheme.colorScheme.onSecondaryContainer,
                        ),
                    ) {
                        Icon(Icons.Outlined.BackHand, contentDescription = "Hands-free")
                    }
                }
            }
        }
        if (BottomBarButton.TEXT_ENTRY in state.bottomButtons) {
            TextPromptToggle(open = state.composerVisible, onClick = onTextPrompt)
        }
        if (BottomBarButton.MEDIA_BUTTONS in state.bottomButtons) {
            MediaKeysToggle(
                on = state.mediaButtons && !state.serviceMusicMode,
                ceded = state.serviceMusicMode,
                onClick = onMediaButtons,
            )
        }
        if (BottomBarButton.MUTE in state.bottomButtons) {
            Tip("Mute - Silence every sound of the app; SMS keep flowing") {
                if (!state.muted) {
                    IconButton(onClick = onMuted) {
                        Icon(
                            Icons.Outlined.VolumeUp,
                            contentDescription = "Mute",
                            tint = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                } else {
                    FilledIconButton(
                        onClick = onMuted,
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
        SmsStatus(state, modifier = Modifier.weight(1f).padding(horizontal = 8.dp))
        SmsTakeButtons(state, onRecord, onCancelTake)
    }
}

/**
 * Shows or hides the composer field: a keyboard, filled while the field
 * is up — the same look the connected bar's toggle has.
 */
@Composable
private fun TextPromptToggle(open: Boolean, onClick: () -> Unit) {
    Tip("Text prompt - Type or dictate into the message field") {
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

/**
 * The media-keys interception toggle: a gamepad — filled while the
 * silent-loop session owns watch/headset/widget keys, hollow when they
 * are free for other apps. Same global armed flag the Blue bar toggles;
 * only the keys' routing is contextual.
 */
@Composable
private fun MediaKeysToggle(on: Boolean, ceded: Boolean, onClick: () -> Unit) {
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

/**
 * The status text inside the bottom row — server-side state only (the
 * user's own transcription lives in the composer now): send results and
 * quiet replies as transient notes over the persistent mute/music/
 * no-number conditions.
 */
@Composable
private fun SmsStatus(state: SmsUiState, modifier: Modifier = Modifier) {
    val status: Pair<String, Color>? = when {
        state.statusNote != null ->
            state.statusNote to MaterialTheme.colorScheme.onSurfaceVariant
        state.musicMode ->
            "music mode — replies stay silent" to MaterialTheme.colorScheme.tertiary
        state.muted ->
            "muted — replies stay silent" to MaterialTheme.colorScheme.tertiary
        state.serverNumber.isBlank() ->
            "no server number — open SMS settings" to MaterialTheme.colorScheme.onSurfaceVariant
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
 * The take buttons: a mic that starts the take and taps again to finish
 * it — amber while the mic opens/transcribes, pulsing red while it
 * listens — and, while the take is live, an X that aborts it and lifts
 * its span out of the draft. The active glyph previews the finish:
 * a stop square while the text lands in the field, a send arrow while
 * finishing ships it.
 */
@Composable
private fun SmsTakeButtons(state: SmsUiState, onRecord: () -> Unit, onCancelTake: () -> Unit) {
    val colors = LocalRecorderColors.current
    val active = state.sttPhase != RunPhase.IDLE
    Row(verticalAlignment = Alignment.CenterVertically) {
        if (active) {
            Tip("Cancel take - Abort the take and lift its text out of the draft") {
                IconButton(onClick = onCancelTake, modifier = Modifier.size(40.dp)) {
                    Icon(
                        Icons.Outlined.Close,
                        contentDescription = "Cancel take",
                        tint = MaterialTheme.colorScheme.error,
                        modifier = Modifier.size(20.dp),
                    )
                }
            }
        }
        Tip(
            when (state.sttPhase) {
                RunPhase.IDLE ->
                    if (state.composerVisible) {
                        "Speak a message - Tap to start, tap again to finish; text lands in the composer at the cursor"
                    } else {
                        "Speak a message - Tap to start, tap again to finish and send it"
                    }
                RunPhase.PREPARING ->
                    "Opening the mic - Tap again to finish the take early"
                RunPhase.LISTENING ->
                    if (state.takeSendsOnFinish) {
                        "Listening - Tap to finish the take and send it"
                    } else {
                        "Listening - Tap to finish; the text lands in the composer at the cursor"
                    }
                RunPhase.FINISHING ->
                    "Transcribing - The take is finishing"
            }
        ) {
            if (!active) {
                IconButton(onClick = onRecord, modifier = Modifier.size(40.dp)) {
                    Icon(
                        Icons.Outlined.Mic,
                        contentDescription = "Speak a message",
                        tint = MaterialTheme.colorScheme.onSurfaceVariant,
                        modifier = Modifier.size(20.dp),
                    )
                }
            } else {
                val alpha = rememberInfiniteTransition(label = "micPulse").animateFloat(
                    initialValue = 1f,
                    targetValue = 0.55f,
                    animationSpec = infiniteRepeatable(tween(700, easing = LinearEasing), RepeatMode.Reverse),
                    label = "micPulseAlpha",
                ).value
                FilledIconButton(
                    onClick = onRecord,
                    enabled = state.sttPhase != RunPhase.FINISHING,
                    colors = IconButtonDefaults.filledIconButtonColors(
                        containerColor = if (state.sttPhase == RunPhase.LISTENING) {
                            colors.recording
                        } else {
                            colors.connecting
                        },
                        contentColor = Color.White,
                    ),
                    modifier = Modifier.size(40.dp).alpha(alpha),
                ) {
                    Icon(
                        if (state.takeSendsOnFinish) {
                            Icons.AutoMirrored.Filled.Send
                        } else {
                            Icons.Outlined.Stop
                        },
                        contentDescription = if (state.takeSendsOnFinish) {
                            "Finish and send the take"
                        } else {
                            "Finish the take"
                        },
                        modifier = Modifier.size(20.dp),
                    )
                }
            }
        }
    }
}
