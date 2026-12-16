package com.bluesmart.recorder.service

import com.bluesmart.recorder.R

/**
 * What a [MediaSlot] can run. The service resolves slot → action before
 * executing, so every media control can be remapped to any action —
 * including [NONE], which ignores the key (and hides a card button).
 *
 * Three faces per action: [label] is the dropdown option in the Takes
 * settings (kept explicit about interrupt vs queue semantics),
 * [displayName] is the media card's button name, [icon] its icon —
 * the last two are context-dependent like today's hardcoded buttons.
 */
enum class MediaAction(
    /** Dropdown option text — explains exactly what the key does. */
    val label: String,
) {
    /**
     * Idle: open a take — a reply running may be interrupted first, per
     * the record-button semantics; recording: stop & send/save.
     */
    TOGGLE_RECORDING("Record / stop & send — may interrupt a reply"),

    /**
     * Record without interrupting a running reply — the prompt waits in
     * the server's conversation queue until the turn closes (today's
     * QUEUE slot behavior).
     */
    ENQUEUE_TAKE("Queue a take — sent when the reply ends"),

    /** Today's dynamic next: discard an open take, queue while a turn runs, record-resume while it only speaks, else ignored. */
    CANCEL_OR_QUEUE("Cancel take / queue behind a reply"),

    /** Repeat the agent's last reply. */
    REPLAY_LAST_RESPONSE("Repeat last reply"),

    /** Discard the open take. */
    CANCEL_CURRENT_TAKE("Cancel take"),

    /** Cancel the take, release media-key capture and stop the service per the normal shutdown. */
    STOP_SERVICE("Stop service"),

    /** Interrupt the open turn/reply without opening a take. */
    INTERRUPT_AGENT("Interrupt the reply"),

    /** Flip the hands-free loop. */
    TOGGLE_HANDS_FREE("Hands-free on/off"),

    /** Stop reply speech — also brakes the hands-free loop until it re-arms. */
    STOP_SPEAKING("Stop speaking"),

    /**
     * The global mute toggled: every sound of the app off — speech,
     * take prompts and earcons — while it keeps working (takes still
     * record and send). Unmuting never starts a take.
     */
    MUTE("Mute on/off — silence every sound of the app"),

    /** Media buttons off — the card gives way to the control panel. */
    DISMISS_MEDIA_BUTTONS("Media keys off"),

    /** Media-key events are ignored; an empty card slot hides the button. */
    NONE("Nothing"),
    ;

    /** The media card's button name for the current state. */
    fun displayName(state: RecorderState): String = when (this) {
        TOGGLE_RECORDING -> if (state.recording) stopLabel(state) else "Record"
        ENQUEUE_TAKE -> "Queue a take"
        CANCEL_OR_QUEUE -> when (ControlPanel.slot(state)) {
            ControlPanel.Slot.CANCEL -> "Cancel take"
            ControlPanel.Slot.RECORD_RESUME -> "Record, reply resumes"
            else -> "Queue a take"
        }
        REPLAY_LAST_RESPONSE -> "Repeat"
        CANCEL_CURRENT_TAKE -> "Cancel take"
        STOP_SERVICE -> "Stop service"
        INTERRUPT_AGENT -> "Interrupt"
        TOGGLE_HANDS_FREE -> "Hands-free"
        STOP_SPEAKING -> "Stop speaking"
        MUTE -> if (state.muted) "Unmute" else "Mute"
        DISMISS_MEDIA_BUTTONS -> "Media keys: on"
        NONE -> ""
    }

    /** The media card's button icon for the current state; [NONE] renders no button. */
    fun icon(state: RecorderState): Int? = when (this) {
        TOGGLE_RECORDING -> if (state.recording) R.drawable.ic_stop else R.drawable.ic_record
        ENQUEUE_TAKE -> R.drawable.ic_queue
        CANCEL_OR_QUEUE -> when (ControlPanel.slot(state)) {
            ControlPanel.Slot.CANCEL -> R.drawable.ic_close
            ControlPanel.Slot.RECORD_RESUME -> R.drawable.ic_mic
            else -> R.drawable.ic_queue
        }
        REPLAY_LAST_RESPONSE -> R.drawable.ic_replay
        CANCEL_CURRENT_TAKE -> R.drawable.ic_close
        STOP_SERVICE -> R.drawable.ic_close
        INTERRUPT_AGENT -> R.drawable.ic_mic
        TOGGLE_HANDS_FREE -> R.drawable.ic_hand
        STOP_SPEAKING -> R.drawable.ic_volume
        // The icon is the state, not the tap's action: a slashed
        // speaker while muted, a plain one while it can be heard.
        MUTE -> if (state.muted) R.drawable.ic_volume_off else R.drawable.ic_volume
        DISMISS_MEDIA_BUTTONS -> R.drawable.ic_media_buttons
        NONE -> null
    }

    /**
     * Short token for the session's artist hint ("Next: queue a take");
     * null when the slot contributes nothing to the hint ([NONE]).
     */
    fun hintLabel(state: RecorderState): String? = when (this) {
        TOGGLE_RECORDING -> when {
            state.connecting -> "cancel"
            state.recording -> stopLabel(state).lowercase()
            else -> "record"
        }
        ENQUEUE_TAKE -> "queue a take"
        CANCEL_OR_QUEUE -> when (ControlPanel.slot(state)) {
            ControlPanel.Slot.CANCEL -> "cancel take"
            ControlPanel.Slot.QUEUE -> "queue a take"
            ControlPanel.Slot.RECORD_RESUME -> "record, reply resumes"
            ControlPanel.Slot.NONE -> "cancel/queue"
        }
        REPLAY_LAST_RESPONSE -> "repeat"
        CANCEL_CURRENT_TAKE -> "cancel take"
        STOP_SERVICE -> "stop service"
        INTERRUPT_AGENT -> "interrupt"
        TOGGLE_HANDS_FREE -> "hands-free"
        STOP_SPEAKING -> "stop speaking"
        MUTE -> if (state.muted) "unmute" else "mute"
        DISMISS_MEDIA_BUTTONS -> "media keys off"
        NONE -> null
    }

    private fun stopLabel(state: RecorderState): String =
        if (state.mode == ServiceMode.BLUE) "Stop & send" else "Stop & save"
}
